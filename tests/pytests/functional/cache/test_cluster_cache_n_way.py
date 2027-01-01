"""
Functional tests for N-way ring cache replication (write + flush).

Scope: real :class:`salt.cache.Cache` instances on real ``localfs``
drivers, a real :class:`salt.cluster.ring.HashRing` with ``replicas=2``
across 3 nodes, and real ``_handle_delegate_cache_write`` /
``_handle_delegate_cache_flush`` peer-side handlers.  The only mocked
seam is :meth:`MasterPubServerChannel.publish_cache_write` /
:meth:`publish_cache_flush` -- those are the wire-publish calls into
the publish daemon loop that neither a unit nor a functional test can
realistically drive without a daemon.

What makes these tests FUNCTIONAL (not unit-flavoured):

1. The Cache facade is **not** mocked.  ``cache.store`` runs the real
   localfs driver write to ``opts["cachedir"]``; ``cache.fetch`` reads
   the real file back.
2. The HashRing is **not** mocked.  Replica sets come from the real
   ``get_replicas`` against real hash positions on real nodes.
3. The peer-side handler (``_handle_delegate_cache_write`` /
   ``_handle_delegate_cache_flush``) runs real code and performs a real
   driver write/flush to the peer's cachedir.
4. The dispatcher (``_run_delegate_cache_write_ring``) runs real code
   against the real ring, with its ``publish_cache_write`` stubbed to
   capture the targets the test asserts on.

What is NOT in scope (lives in integration tests):

* Multiple daemons talking over the real event bus.
* The sender-side ``filter_joined_pushers`` + pending-queue path
  **is** exercised here (as a pure in-process test), but without a
  real pusher socket -- the "pusher" is a tiny fake that captures
  publishes so we can assert flush-out order.
"""

import pathlib

import pytest

import salt.cache
import salt.cache._cluster_replicator as replicator
import salt.channel.server
import salt.master
from salt.cluster.ring import HashRing
from tests.support.mock import AsyncMock, MagicMock, patch

# ---------------------------------------------------------------------------
# Constants + fixtures
# ---------------------------------------------------------------------------

NODES = ["master-A", "master-B", "master-C"]
RING_REPLICAS = 2
BANK = "resources"


def _ring_three_nodes():
    """Fresh HashRing with 3 nodes and replicas=2 -- matches the spec."""
    return HashRing(nodes=NODES, replicas=RING_REPLICAS)


def _pick_key_with_replica_set(ring, *, require_in, require_out):
    """
    Return the first string key whose replica set CONTAINS every node
    in ``require_in`` and EXCLUDES every node in ``require_out``.

    Lets a test request "a key that hashes so master-A is the only
    non-replica" deterministically.
    """
    require_in = set(require_in)
    require_out = set(require_out)
    for i in range(500):
        candidate = f"ring-n-way-key-{i}"
        reps = set(ring.get_replicas(candidate))
        if require_in.issubset(reps) and reps.isdisjoint(require_out):
            return candidate
    raise RuntimeError(
        f"no key in the first 500 candidates matched in={sorted(require_in)} "
        f"out={sorted(require_out)}"
    )


def _cluster_opts(node_id, cachedir, *, flush_repl=True):
    """
    Opts for a clustered master using a per-node cachedir and the
    localfs cache driver.  Cluster + isolated-FS preconditions are
    satisfied so the replication gates fire.
    """
    return {
        "id": node_id,
        "cache": "localfs",
        "memcache_expire_seconds": 0,
        "memcache_max_items": 0,
        "memcache_full_cleanup": False,
        "memcache_debug": False,
        "cachedir": str(cachedir),
        "cluster_id": "test-cluster",
        "cluster_peers": [n for n in NODES if n != node_id],
        "cluster_isolated_filesystem": True,
        "cluster_cache_flush_replication": flush_repl,
        "cluster_cache_routing": {BANK: "ring"},
        "sock_dir": str(cachedir),
    }


@pytest.fixture
def per_node_cachedirs(tmp_path):
    """Per-node cachedir trees so a write on one is invisible to peers via disk."""
    paths = {}
    for n in NODES:
        p = tmp_path / n
        p.mkdir()
        paths[n] = p
    return paths


@pytest.fixture
def originator_opts(per_node_cachedirs):
    """Opts for master-A (the originator in most tests)."""
    return _cluster_opts("master-A", per_node_cachedirs["master-A"])


@pytest.fixture
def peer_opts_b(per_node_cachedirs):
    return _cluster_opts("master-B", per_node_cachedirs["master-B"])


@pytest.fixture
def peer_opts_c(per_node_cachedirs):
    return _cluster_opts("master-C", per_node_cachedirs["master-C"])


@pytest.fixture
def ring_replicas_2():
    """A real HashRing, 3 nodes, replicas=2."""
    return _ring_three_nodes()


@pytest.fixture(autouse=True)
def _reset_pending_state():
    """
    Clear any process-wide pending-queue state between tests so tests
    don't see queue entries from earlier runs.  The replicator module
    exposes ``_reset_pending_state`` for exactly this.
    """
    replicator._reset_pending_state()
    yield
    replicator._reset_pending_state()


@pytest.fixture
def fired_events(monkeypatch):
    """
    Short-circuit ``_fire_payload`` so the replicator's fire-functions
    DON'T attempt to open a real ``MasterEvent`` handle during the
    functional test run (no master daemon, no sock_dir listener).

    Returns a list onto which every fired ``(tag, payload)`` pair is
    appended so the test body can introspect which seams fired what.
    Tests that want to see call counts for a specific fire-function
    patch ``fire_peer_cache_flush`` etc. directly on top of this stub.
    """
    fired = []

    def fake_fire(opts, payload, tag="cluster/runner/delegate_cache_write"):
        fired.append((tag, payload))

    monkeypatch.setattr(replicator, "_fire_payload", fake_fire)
    return fired


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_channel(opts):
    """
    Build a stripped-down ``MasterPubServerChannel`` -- same ``__new__``
    pattern the unit tests use -- with an AsyncMock
    ``publish_cache_write`` / ``publish_cache_flush`` so the test
    captures targets.
    """
    ch = salt.channel.server.MasterPubServerChannel.__new__(
        salt.channel.server.MasterPubServerChannel
    )
    ch.opts = opts
    ch.publish_cache_write = AsyncMock(name="publish_cache_write")
    ch.publish_cache_flush = AsyncMock(name="publish_cache_flush")
    return ch


def _real_cache(opts):
    """Build a real ``salt.cache.Cache`` on the given opts."""
    return salt.cache.Cache(opts)


# ---------------------------------------------------------------------------
# Section 1 -- Originator fires the expected number of events, dispatcher
# resolves the expected replica set, peer-apply lands on disk
# ---------------------------------------------------------------------------


async def test_originator_store_fires_delegate_event_and_dispatcher_hits_two_peers(
    originator_opts,
    peer_opts_b,
    peer_opts_c,
    per_node_cachedirs,
    ring_replicas_2,
    fired_events,
):
    """
    End-to-end originator-side chain, one key:

    1. Originator (master-A) ``cache.store(bank, key, data)``:
       * writes to master-A's localfs
       * fires one ``cluster/runner/delegate_cache_flush`` ... no, this
         is a write: fires one ``cluster/runner/delegate_cache_write``
         payload with ``write_kind=ring``.
    2. Feed that payload into the real
       ``_run_delegate_cache_write_ring`` dispatcher on a channel bound
       to master-A's opts (the real ``get_replicas(key)`` resolves
       the N-way target set).
    3. Choose a key whose replica set is {B, C} so A is the non-replica
       -- originator-side local write stands even though A isn't a
       replica (originator always applies locally first).  The
       dispatcher publishes to both B and C.
    """
    key = _pick_key_with_replica_set(
        ring_replicas_2, require_in=("master-B", "master-C"), require_out=("master-A",)
    )

    # Step 1: originator store.  The real Cache runs the real localfs
    # driver write and fires a replicator event via fire_delegate_cache_write.
    originator_cache = _real_cache(originator_opts)
    originator_cache.store(BANK, key, {"value": "a-wrote-this"})

    # Local write landed on master-A's disk.
    assert originator_cache.fetch(BANK, key) == {"value": "a-wrote-this"}

    # Exactly one payload was fired by the originator (the ring-mode
    # delegate write).  The ``fired_events`` fixture captured it.
    assert len(fired_events) == 1, f"expected 1 fired event, got {fired_events!r}"
    tag, payload = fired_events[0]
    assert tag == "cluster/runner/delegate_cache_write"
    assert payload["bank"] == BANK
    assert payload["key"] == key
    assert payload["write_kind"] == "ring"
    assert payload["originating_master"] == "master-A"

    # Step 2: drive that payload into the real dispatcher.  The
    # dispatcher consults the ring + publishes per non-self replica.
    channel = _make_channel(originator_opts)
    with patch(
        "salt.cache._cluster_replicator._get_resource_index_ring",
        return_value=ring_replicas_2,
    ), patch(
        "salt.cluster.node_id",
        return_value="master-A",
    ):
        await channel._run_delegate_cache_write_ring(payload, batched=False)

    # replicas={B, C}, self=A -> 2 publishes, one per non-self replica.
    assert channel.publish_cache_write.await_count == 2
    got_targets = {
        call.kwargs.get("target_master")
        for call in channel.publish_cache_write.await_args_list
    }
    assert got_targets == {"master-B", "master-C"}


async def test_originator_in_replica_set_dispatcher_publishes_to_other_replica_only(
    originator_opts,
    ring_replicas_2,
):
    """
    Pick a key whose replica set INCLUDES master-A (originator in set).
    The dispatcher must publish to exactly the OTHER replica, not to
    self.  The originator already applied the local write; self never
    re-fans to itself.
    """
    key = _pick_key_with_replica_set(
        ring_replicas_2, require_in=("master-A",), require_out=()
    )
    # Resolve what the other replica actually is -- deterministic.
    replicas = ring_replicas_2.get_replicas(key)
    assert len(replicas) == 2
    assert "master-A" in replicas
    other = next(r for r in replicas if r != "master-A")

    channel = _make_channel(originator_opts)
    payload = {
        "bank": BANK,
        "key": key,
        "data": {"v": 1},
        "expires": None,
        "originating_master": "master-A",
        "write_kind": "ring",
    }
    with patch(
        "salt.cache._cluster_replicator._get_resource_index_ring",
        return_value=ring_replicas_2,
    ), patch(
        "salt.cluster.node_id",
        return_value="master-A",
    ):
        await channel._run_delegate_cache_write_ring(payload, batched=False)

    assert channel.publish_cache_write.await_count == 1
    _, kwargs = channel.publish_cache_write.await_args
    assert kwargs.get("target_master") == other


# ---------------------------------------------------------------------------
# Section 2 -- Peer-side apply lands on the peer's disk
# ---------------------------------------------------------------------------


def test_peer_apply_writes_payload_to_peer_localfs(
    peer_opts_b,
    per_node_cachedirs,
):
    """
    Fabricate a peer-apply payload (as the daemon would deliver it)
    and feed it to the REAL ``_handle_delegate_cache_write``.  The
    peer's localfs on disk must contain the value afterwards.
    """
    payload = {
        "bank": BANK,
        "key": "peer-apply-key-1",
        "data": {"wrote": "originator"},
        "expires": None,
        "originating_master": "master-A",
        "write_kind": "ring",
    }

    applied = replicator._handle_delegate_cache_write(peer_opts_b, payload)
    assert applied is True

    # Verify the value really landed on peer B's disk (independent read).
    assert _real_cache(peer_opts_b).fetch(BANK, "peer-apply-key-1") == {
        "wrote": "originator"
    }
    # And the file exists under master-B's cachedir, not anywhere
    # under master-A's or master-C's.
    b_dir = pathlib.Path(peer_opts_b["cachedir"])
    assert any(b_dir.rglob("peer-apply-key-1.p"))


def test_peer_apply_loop_break_when_originator_matches_self(
    peer_opts_b,
    per_node_cachedirs,
):
    """
    Payload with ``originating_master == opts["id"]`` must be dropped;
    no local write occurs.  This is the bus-bounce loop guard.
    """
    pre_existing = _real_cache(peer_opts_b).fetch(BANK, "loop-break-key")
    assert not pre_existing  # localfs returns {} for missing

    payload = {
        "bank": BANK,
        "key": "loop-break-key",
        "data": {"should": "be dropped"},
        "expires": None,
        "originating_master": peer_opts_b["id"],  # same as self
        "write_kind": "ring",
    }
    applied = replicator._handle_delegate_cache_write(peer_opts_b, payload)
    assert applied is False

    # And the peer's disk is still empty for that key.
    assert not _real_cache(peer_opts_b).fetch(BANK, "loop-break-key")


# ---------------------------------------------------------------------------
# Section 3 -- Flush replication round trip + opt-out
# ---------------------------------------------------------------------------


def test_flush_round_trip_removes_key_on_peer(
    originator_opts,
    peer_opts_b,
    per_node_cachedirs,
):
    """
    Peer applied a write, then the originator flushes.  Feeding the
    flush payload into the peer's ``_handle_delegate_cache_flush``
    removes the key from the peer's local driver.
    """
    # Seed peer's disk with the key (simulating a prior peer-apply).
    peer_cache = _real_cache(peer_opts_b)
    peer_cache.store(BANK, "flush-rt-key", {"v": 1}, _already_replicated=True)
    assert peer_cache.fetch(BANK, "flush-rt-key") == {"v": 1}

    # Originator flushes.  The originator's local driver flush is not
    # relevant here; we're asserting that feeding the peer the flush
    # payload clears the peer.
    flush_payload = {
        "bank": BANK,
        "key": "flush-rt-key",
        "originating_master": originator_opts["id"],
        "write_kind": "ring",
    }
    applied = replicator._handle_delegate_cache_flush(peer_opts_b, flush_payload)
    assert applied is True

    assert not peer_cache.fetch(BANK, "flush-rt-key")


def test_flush_opt_out_suppresses_fanout(originator_opts, per_node_cachedirs):
    """
    ``cluster_cache_flush_replication=False`` on the originator opts:
    local flush still runs, but ``fire_delegate_cache_flush`` /
    ``fire_peer_cache_flush`` must NOT be called -- the peer side sees
    nothing.

    Assertion: patch both flush-fire seams to MagicMocks; assert zero
    calls after ``cache.flush`` under opt-out.
    """
    opts = dict(originator_opts)
    opts["cluster_cache_flush_replication"] = False

    cache = _real_cache(opts)
    cache.store(BANK, "opt-out-key", {"x": 1})

    with patch(
        "salt.cache._cluster_replicator.fire_peer_cache_flush",
        MagicMock(name="fire_peer_cache_flush"),
    ) as peer_f, patch(
        "salt.cache._cluster_replicator.fire_delegate_cache_flush",
        MagicMock(name="fire_delegate_cache_flush"),
    ) as ring_f:
        cache.flush(BANK, "opt-out-key")

    # No fan-out fired.
    assert peer_f.call_count == 0
    assert ring_f.call_count == 0
    # Local flush ran -- disk no longer has the key.
    assert not cache.fetch(BANK, "opt-out-key")


def test_flush_default_fires_delegate_flush(
    originator_opts,
    per_node_cachedirs,
    ring_replicas_2,
    fired_events,
):
    """
    Flush replication opt defaults to on; routing resolves ``BANK`` to
    ``ring``; ``Cache.flush`` must therefore fire a
    ``cluster/runner/delegate_cache_flush`` event exactly once with
    ``write_kind=ring``.  The dispatcher-side expansion of that event
    into N publishes is covered by
    ``test_flush_default_dispatcher_hits_replicas``.
    """
    key = _pick_key_with_replica_set(
        ring_replicas_2, require_in=("master-B", "master-C"), require_out=("master-A",)
    )
    cache = _real_cache(originator_opts)
    cache.store(BANK, key, {"v": "to-flush"})

    # Clear the fire-capture list so the write's fire() doesn't
    # pollute the flush assertion.
    fired_events.clear()

    cache.flush(BANK, key)
    assert len(fired_events) == 1, f"expected 1 flush event fired, got {fired_events!r}"
    tag, payload = fired_events[0]
    assert tag == "cluster/runner/delegate_cache_flush"
    assert payload["bank"] == BANK
    assert payload["key"] == key
    assert payload["write_kind"] == "ring"
    assert payload["originating_master"] == "master-A"
    # Local flush also ran -- disk is empty for that key.
    assert not cache.fetch(BANK, key)


async def test_flush_default_dispatcher_hits_replicas(
    originator_opts,
    ring_replicas_2,
):
    """
    Drive a flush payload through the real
    ``_run_delegate_cache_flush`` dispatcher with ring replicas = {B, C}
    and assert two ``publish_cache_flush`` calls, one per non-self
    replica.
    """
    key = _pick_key_with_replica_set(
        ring_replicas_2, require_in=("master-B", "master-C"), require_out=("master-A",)
    )
    channel = _make_channel(originator_opts)
    flush_payload = {
        "bank": BANK,
        "key": key,
        "originating_master": "master-A",
        "write_kind": "ring",
    }
    with patch(
        "salt.cache._cluster_replicator._get_resource_index_ring",
        return_value=ring_replicas_2,
    ), patch(
        "salt.cluster.node_id",
        return_value="master-A",
    ):
        await channel._run_delegate_cache_flush(flush_payload)

    assert channel.publish_cache_flush.await_count == 2
    got_targets = {
        call.kwargs.get("target_master")
        for call in channel.publish_cache_flush.await_args_list
    }
    assert got_targets == {"master-B", "master-C"}


# ---------------------------------------------------------------------------
# Section 4 -- Pending queue + handshake-driven drain
# ---------------------------------------------------------------------------


class _FakePusher:
    """
    Minimal stand-in for a real ``Pusher`` object.  Captures published
    event bytes so a test can assert ordering + count.
    """

    def __init__(self, pull_host):
        self.pull_host = pull_host
        self.published = []

    async def publish(self, event):
        self.published.append(event)


def test_filter_joined_pushers_enqueues_pending_for_unjoined_peer(originator_opts):
    """
    A pusher whose peer has not yet completed the handshake must be
    captured on the pending queue via ``enqueue_pending``.
    """
    joined_pusher = _FakePusher("master-B")
    unjoined_pusher = _FakePusher("master-C")

    # discover_replies contains only B; peer_keys has B's key only.
    # So master-B is considered joined, master-C is not.
    discover_replies = {"master-B"}
    peer_keys = {"master-B": b"B-session"}
    event = replicator.PendingEvent(
        kind="cache",
        event=b"fake-payload-bytes",
        tag="cluster/peer/delegate-cache-write",
        bank=BANK,
        key="pending-queue-key",
        cluster_aes_fp="deadbeef",
    )

    kept, skipped = replicator.filter_joined_pushers(
        [joined_pusher, unjoined_pusher],
        discover_replies,
        peer_keys,
        originator_opts,
        context="functional-test",
        pending_event=event,
    )
    assert kept == [joined_pusher]
    assert skipped == [unjoined_pusher]
    assert replicator.pending_queue_depth("master-C") == 1
    assert replicator.pending_queue_depth("master-B") == 0


async def test_flush_pending_for_peer_publishes_queued_event(originator_opts):
    """
    After a peer joins, ``flush_pending_for_peer`` with the now-joined
    pusher publishes the queued pre-encrypted bytes through that
    pusher.  Assert the pusher's ``.publish`` was called with the exact
    bytes the queue held.
    """

    # Install a cluster_aes so the fingerprint check passes.
    class _Secret:
        value = b"test-aes-key-functional"

    salt.master.SMaster.secrets["cluster_aes"] = {"secret": _Secret()}
    stamped_fp = replicator._current_cluster_aes_fp()
    assert stamped_fp != "<unavailable>"

    event = replicator.PendingEvent(
        kind="cache",
        event=b"opaque-pre-encrypted-bytes",
        tag="cluster/peer/delegate-cache-write",
        bank=BANK,
        key="drain-key",
        cluster_aes_fp=stamped_fp,
    )
    replicator.enqueue_pending("master-C", event, opts=originator_opts)
    assert replicator.pending_queue_depth("master-C") == 1

    pusher = _FakePusher("master-C")
    flushed = await replicator.flush_pending_for_peer(
        "master-C", [pusher], opts=originator_opts
    )

    assert flushed == 1
    assert pusher.published == [b"opaque-pre-encrypted-bytes"]
    assert replicator.pending_queue_depth("master-C") == 0


async def test_flush_pending_drops_entry_when_cluster_aes_rotated(originator_opts):
    """
    Enqueue an event stamped with one cluster_aes fingerprint.  Rotate
    the cluster_aes.  Drain the queue: the stamped fp no longer
    matches the current fp, so the entry is DROPPED (not published).
    This is the D-1b correctness invariant the review approved.
    """

    class _SecretA:
        value = b"initial-cluster-aes"

    class _SecretB:
        value = b"rotated-cluster-aes"

    salt.master.SMaster.secrets["cluster_aes"] = {"secret": _SecretA()}
    initial_fp = replicator._current_cluster_aes_fp()
    assert initial_fp != "<unavailable>"

    event = replicator.PendingEvent(
        kind="cache",
        event=b"pre-rotation-bytes",
        tag="cluster/peer/delegate-cache-write",
        bank=BANK,
        key="rotate-victim-key",
        cluster_aes_fp=initial_fp,  # stamped BEFORE rotation
    )
    replicator.enqueue_pending("master-C", event, opts=originator_opts)
    assert replicator.pending_queue_depth("master-C") == 1

    # Rotate cluster_aes.
    salt.master.SMaster.secrets["cluster_aes"] = {"secret": _SecretB()}
    rotated_fp = replicator._current_cluster_aes_fp()
    assert rotated_fp != initial_fp

    pusher = _FakePusher("master-C")
    flushed = await replicator.flush_pending_for_peer(
        "master-C", [pusher], opts=originator_opts
    )

    # Entry was dropped, not published.
    assert flushed == 0
    assert pusher.published == []
    assert replicator.pending_queue_depth("master-C") == 0


# ---------------------------------------------------------------------------
# Section 5 -- replicas=1 collapse to 1-of-N (bytewise identical to pre-N-way)
# ---------------------------------------------------------------------------


async def test_replicas_1_collapses_to_single_peer_publish(originator_opts):
    """
    With ``replicas=1`` on the ring: for a key whose primary is NOT
    self, exactly one publish fires with ``target_master=primary``.
    Collapses to the pre-N-way one-of-N path.
    """
    ring = HashRing(nodes=NODES, replicas=1)
    # Pick a key whose owner != master-A.
    candidate = None
    for i in range(500):
        k = f"collapse-key-{i}"
        if ring.get_owner(k) != "master-A":
            candidate = k
            break
    assert candidate is not None
    primary = ring.get_owner(candidate)

    channel = _make_channel(originator_opts)
    payload = {
        "bank": BANK,
        "key": candidate,
        "data": {"v": 1},
        "expires": None,
        "originating_master": "master-A",
        "write_kind": "ring",
    }
    with patch(
        "salt.cache._cluster_replicator._get_resource_index_ring",
        return_value=ring,
    ), patch(
        "salt.cluster.node_id",
        return_value="master-A",
    ):
        await channel._run_delegate_cache_write_ring(payload, batched=False)

    assert channel.publish_cache_write.await_count == 1
    _, kwargs = channel.publish_cache_write.await_args
    assert kwargs.get("target_master") == primary


# ---------------------------------------------------------------------------
# Section 7a -- Per-(originator, bank) FIFO executor preserves write/flush
# ordering on the peer apply side  [P1.1 regression]
# ---------------------------------------------------------------------------


def test_cache_apply_executor_evicts_oldest_on_lru_overflow(peer_opts_b):
    """
    [A15 regression]  Pre-A15 ``_CACHE_APPLY_EXECUTORS`` was a plain
    dict that never evicted.  A stale (originator, bank) pair (e.g.,
    a master renamed or evicted from the cluster) or a bug that
    generated unsanitised bank names leaked a persistent single-
    worker ThreadPoolExecutor -- one real OS thread -- per unique
    pair forever.

    A15 made the dict an LRU-capped OrderedDict.  Inserting entries
    beyond the cap evicts the oldest one (and shuts its executor
    down with cancel_futures=True).  Hot keys stay resident via a
    move_to_end bump on access.
    """
    # Clear the module-level state so the test is deterministic.
    replicator._CACHE_APPLY_EXECUTORS.clear()
    # Cap at 3 so the test is small.  Insert 4 -> oldest evicted.
    e1 = replicator._get_cache_apply_executor("m1", "bank1", max_entries=3)
    e2 = replicator._get_cache_apply_executor("m2", "bank1", max_entries=3)
    e3 = replicator._get_cache_apply_executor("m3", "bank1", max_entries=3)
    assert set(replicator._CACHE_APPLY_EXECUTORS) == {
        ("m1", "bank1"),
        ("m2", "bank1"),
        ("m3", "bank1"),
    }
    # Fourth entry triggers eviction of the oldest ("m1", "bank1").
    e4 = replicator._get_cache_apply_executor("m4", "bank1", max_entries=3)
    assert (
        "m1",
        "bank1",
    ) not in replicator._CACHE_APPLY_EXECUTORS, (
        "oldest entry must be evicted on LRU overflow"
    )
    assert set(replicator._CACHE_APPLY_EXECUTORS) == {
        ("m2", "bank1"),
        ("m3", "bank1"),
        ("m4", "bank1"),
    }
    # The evicted executor was shut down -- submit() raises
    # RuntimeError on a shut-down ThreadPoolExecutor.
    with pytest.raises(RuntimeError):
        e1.submit(lambda: None)
    # Live executors still work.
    for ex in (e2, e3, e4):
        ex.submit(lambda: None).result(timeout=5)


def test_cache_apply_executor_touch_promotes_to_mru(peer_opts_b):
    """
    [A15 regression]  Each access of an existing executor bumps it
    to most-recently-used so a HOT entry never gets evicted ahead of
    an idle one.  If we access m1 after inserting m2/m3, then insert
    m4 at a cap of 3, the evicted one should be m2 (not m1).
    """
    replicator._CACHE_APPLY_EXECUTORS.clear()
    replicator._get_cache_apply_executor("m1", "bank", max_entries=3)
    replicator._get_cache_apply_executor("m2", "bank", max_entries=3)
    replicator._get_cache_apply_executor("m3", "bank", max_entries=3)
    # Touch m1 -> becomes MRU.
    replicator._get_cache_apply_executor("m1", "bank", max_entries=3)
    # Insert m4 -> cap forces an eviction; m2 (now LRU) goes.
    replicator._get_cache_apply_executor("m4", "bank", max_entries=3)
    assert ("m2", "bank") not in replicator._CACHE_APPLY_EXECUTORS
    assert ("m1", "bank") in replicator._CACHE_APPLY_EXECUTORS


def test_cache_apply_executor_warns_on_lru_eviction_with_pending(peer_opts_b, caplog):
    """
    [R3.3 regression]  When the LRU cap is exceeded the oldest
    executor gets ``shutdown(cancel_futures=True)``; every queued but
    not-yet-started peer-apply task is silently cancelled, and the
    discarded Future at the dispatch site gives the operator zero
    visibility of the drop.

    R3.3 emits a WARN before the shutdown that names the evicted
    (originator, bank) pair and the pending-task count sampled from
    the ThreadPoolExecutor's internal ``_work_queue``.  Operators who
    see repeated WARNs here should raise
    ``_CACHE_APPLY_EXECUTORS_DEFAULT_MAX`` or audit why so many
    (originator, bank) pairs are churning.
    """
    import logging as _logging
    import threading as _threading

    replicator._CACHE_APPLY_EXECUTORS.clear()
    caplog.set_level(_logging.WARNING, logger="salt.cache._cluster_replicator")

    # Grab the evict-candidate executor and block its single worker on
    # a gate so we can enqueue follow-up tasks that will still be
    # pending at shutdown time.
    gate = _threading.Event()
    e1 = replicator._get_cache_apply_executor("m1", "bank1", max_entries=3)
    e1.submit(gate.wait)  # occupies the worker
    # Three pending tasks stacked behind the gate on e1's work queue.
    e1.submit(lambda: None)
    e1.submit(lambda: None)
    e1.submit(lambda: None)
    # Fill to cap with other keys...
    replicator._get_cache_apply_executor("m2", "bank1", max_entries=3)
    replicator._get_cache_apply_executor("m3", "bank1", max_entries=3)
    # ... then one more insert triggers LRU eviction of ("m1", "bank1").
    try:
        replicator._get_cache_apply_executor("m4", "bank1", max_entries=3)

        # A WARN was logged for the eviction, naming the originator,
        # the bank, and a non-zero pending count.
        matching = [
            rec
            for rec in caplog.records
            if "LRU-evicting" in rec.message
            and "'m1'" in rec.message
            and "'bank1'" in rec.message
        ]
        assert len(matching) == 1, (
            f"expected one R3.3 LRU-eviction WARN naming ('m1', 'bank1'); "
            f"got {[(r.levelname, r.message) for r in caplog.records]!r}"
        )
        # The WARN should report a non-zero pending count (the three
        # queued tasks behind the gate).
        warn_msg = matching[0].message
        assert (
            "drop ~3" in warn_msg or "drop ~2" in warn_msg
        ), f"expected pending count of ~3 queued tasks in WARN; got {warn_msg!r}"
    finally:
        # Let the gate drop so the shut-down executor's worker can
        # exit cleanly.
        gate.set()


def test_cache_apply_executor_preserves_write_flush_order(peer_opts_b):
    """
    [P1.1 regression - helper FIFO invariant]  Submit a slow write and
    a fast flush to the per-(originator, bank) executor in that order.
    The flush MUST complete AFTER the write (FIFO) so a write-then-
    flush on the originator produces a write-then-flush on the peer.

    This test only verifies the helper's FIFO invariant; it does NOT
    verify the dispatcher wires through it.  That gap is closed by
    ``test_handle_pool_publish_routes_cache_apply_to_per_bank_executor``
    [A4] which drives ``handle_pool_publish`` end-to-end and asserts
    the spy on ``_get_cache_apply_executor`` is called with the
    payload's ``(originating_master, bank)`` tuple.
    """
    import time

    executor = replicator._get_cache_apply_executor("master-A", BANK)
    # Serialised order of task completions.
    completed = []

    def _slow_write():
        # Give the flush plenty of time to overtake if it is going to.
        time.sleep(0.05)
        completed.append("write")

    def _fast_flush():
        completed.append("flush")

    # Submit write first, then flush.  FIFO guarantee: write
    # completes before flush.
    write_fut = executor.submit(_slow_write)
    flush_fut = executor.submit(_fast_flush)
    # Join.
    write_fut.result(timeout=5)
    flush_fut.result(timeout=5)

    assert completed == ["write", "flush"]
    # Executors for different (originator, bank) are distinct so
    # inter-bank traffic parallelises.
    other = replicator._get_cache_apply_executor("master-A", "other-bank")
    assert other is not executor
    # Same (originator, bank) returns the SAME executor so successive
    # submissions share the FIFO queue.
    assert replicator._get_cache_apply_executor("master-A", BANK) is executor


async def test_handle_pool_publish_routes_cache_apply_to_per_bank_executor(
    peer_opts_b,
):
    """
    [A4 regression]  The P1.1 regression test above only exercises
    the helper in isolation.  Reverting the dispatcher wiring in
    ``handle_pool_publish`` at the delegate-cache-write and delegate-
    cache-flush sites (so they go through ``run_in_executor(None, ...)``
    again) leaves that test passing because the helper itself is
    unchanged.  The REAL protection -- the per-(originator, bank)
    executor keyed by the payload tuple -- lives at the dispatcher
    sites in ``salt/channel/server.py``.

    This test drives ``handle_pool_publish`` with a delegate-cache-
    write event, then a delegate-cache-flush event, and asserts the
    spy on ``_get_cache_apply_executor`` received the
    ``(originating_master, bank)`` tuple from each payload.  If the
    wiring is reverted (helper intact, run_in_executor(None, ...)
    restored) the spy is never called and the test fails.
    """
    import salt.channel.server as server_mod
    import salt.crypt
    import salt.master
    import salt.utils.event

    # Install a fake cluster_aes secret so the Crypticle path works.
    class _Secret:
        value = salt.crypt.Crypticle.generate_key_string()

    secrets_patch = patch.dict(
        salt.master.SMaster.secrets, {"cluster_aes": {"secret": _Secret()}}
    )

    channel = server_mod.MasterPubServerChannel.__new__(
        server_mod.MasterPubServerChannel
    )
    channel.opts = dict(peer_opts_b)
    channel._raft_dispatcher = None
    channel._raft_service = None
    # The wired dispatcher uses ``loop.run_in_executor`` on the per-
    # (originator, bank) executor.  Stub the two class methods the
    # executor targets so the test is pure: we assert the executor
    # LOOKUP is correct; the handler body itself is exercised by
    # other tests.
    channel._handle_delegate_cache_write = MagicMock(name="_handle_cw")
    channel._handle_delegate_cache_flush = MagicMock(name="_handle_cf")
    # Barrier pathways must not trigger on these payloads -- no
    # active session.
    channel._cache_bank_barriers = {}
    channel._cache_bank_barrier_lock = __import__("threading").Lock()
    # Install a working _cache_bank_barrier_active_locked stub if the
    # real method references state we didn't set up.  The real method
    # only walks ``_cache_bank_barriers``; empty dict => always
    # inactive.

    write_payload = {
        "originating_master": "master-A",
        "bank": BANK,
        "key": "rr-exec-1",
        "data": {"x": 1},
    }
    flush_payload = {
        "originating_master": "master-A",
        "bank": BANK,
        "key": "rr-exec-1",
    }
    # Encode payloads with the real Crypticle so the live code path
    # decodes them.  The event frame is salt.utils.event.SaltEvent.pack(tag, data).
    with secrets_patch:
        crypticle = salt.crypt.Crypticle(channel.opts, _Secret.value)
        wire_write = salt.utils.event.SaltEvent.pack(
            "cluster/peer/delegate-cache-write", crypticle.dumps(write_payload)
        )
        wire_flush = salt.utils.event.SaltEvent.pack(
            "cluster/peer/delegate-cache-flush", crypticle.dumps(flush_payload)
        )

        seen_exec_keys = []
        real_get = replicator._get_cache_apply_executor

        def _spy(originator, bank):
            seen_exec_keys.append((originator, bank))
            return real_get(originator, bank)

        with patch.object(replicator, "_get_cache_apply_executor", side_effect=_spy):
            await channel.handle_pool_publish(wire_write)
            await channel.handle_pool_publish(wire_flush)
            # Both dispatchers run the submitted callable on the
            # executor's worker thread via ``run_in_executor``.  Yield
            # until those executor-submitted callables complete so the
            # MagicMock handlers record their call.  Each submission
            # returns a Future we don't capture directly; a short sleep
            # lets the single-worker thread drain both tasks.
            import asyncio as _aio

            for _ in range(50):
                if (
                    channel._handle_delegate_cache_write.call_count >= 1
                    and channel._handle_delegate_cache_flush.call_count >= 1
                ):
                    break
                await _aio.sleep(0.02)

    # The dispatcher MUST have called the spy with (originator, bank)
    # for BOTH the write and the flush -- this is the exact tuple
    # that keys the FIFO executor and makes the fix real.
    assert ("master-A", BANK) in seen_exec_keys, (
        "handle_pool_publish did not route delegate-cache-write through "
        f"_get_cache_apply_executor; seen={seen_exec_keys!r}"
    )
    # Must have been called TWICE with the same tuple (once per
    # dispatcher).  If only one site was wired (write but not flush,
    # or vice versa) the count drops to one and we catch the half-
    # revert.
    assert (
        seen_exec_keys.count(("master-A", BANK)) == 2
    ), f"expected both dispatchers to hit the executor; seen={seen_exec_keys!r}"

    # Handlers were invoked via the executor (proves wiring did not
    # silently skip).
    assert channel._handle_delegate_cache_write.call_count == 1
    assert channel._handle_delegate_cache_flush.call_count == 1


# ---------------------------------------------------------------------------
# Section 7 -- Bank-wide flush under ring routing must round-trip cleanly
# [P0.1 regression]
# ---------------------------------------------------------------------------


async def test_bank_wide_flush_under_ring_routes_through_broadcast(
    originator_opts,
    ring_replicas_2,
    fired_events,
):
    """
    ``Cache.flush(bank, key=None)`` on a ring-routed bank must fire the
    replicator flush path AND the dispatcher must broadcast without
    raising -- previously ``ring.get_replicas(None)`` TypeError'd
    inside the fire-and-forget asyncio task, silently dropping the
    bank-wide flush.

    This test goes end-to-end: real Cache.flush -> real
    fire_delegate_cache_flush -> real _run_delegate_cache_flush_ring,
    with publish_cache_flush stubbed so we can inspect the dispatch.
    """
    cache = _real_cache(originator_opts)
    # Store something so the local flush has work to do.
    cache.store(BANK, "warm-up-key", {"x": 1})
    fired_events.clear()

    cache.flush(BANK, key=None)

    # One replicator event fired for the bank-wide flush.
    assert len(fired_events) == 1, f"expected 1 fired event, got {fired_events!r}"
    tag, payload = fired_events[0]
    assert tag == "cluster/runner/delegate_cache_flush"
    assert payload["bank"] == BANK
    assert payload["key"] is None
    assert payload["write_kind"] == "ring"

    # Drive that payload through the real dispatcher.  Pre-fix this
    # raised TypeError; post-fix it broadcasts.
    channel = _make_channel(originator_opts)
    with patch(
        "salt.cache._cluster_replicator._get_resource_index_ring",
        return_value=ring_replicas_2,
    ), patch(
        "salt.cluster.node_id",
        return_value="master-A",
    ):
        # Must not raise.
        await channel._run_delegate_cache_flush_ring(payload)

    # Exactly one broadcast publish with no target_master.
    assert channel.publish_cache_flush.await_count == 1
    args, kwargs = channel.publish_cache_flush.await_args
    assert args == (BANK, None, "master-A")
    assert "target_master" not in kwargs
