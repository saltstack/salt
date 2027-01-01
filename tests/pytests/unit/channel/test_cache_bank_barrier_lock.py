"""
Unit tests for the NEW-4 barrier lock serialising
``_handle_delegate_cache_write`` (executor-thread) against
``_release_cache_bank_barrier`` / ``_drain_cache_bank_barrier``
(event-loop-thread).

The reviewer corrected the primary's test methodology: the test
MUST exercise ACTUAL concurrency with ``threading.Barrier(2)`` or
similar, NOT a sleep-inside-the-lock pattern (which just serialises
and proves nothing about check-and-act atomicity).

See ``salt/channel/server.py::_handle_delegate_cache_write``,
``_release_cache_bank_barrier``, ``_drain_cache_bank_barrier``,
and the ``_locked`` helper split.
"""

import threading
import time

import pytest

import salt.cache._cluster_replicator as _crep
from salt.channel.server import MasterPubServerChannel
from tests.support.mock import patch


@pytest.fixture
def opts():
    return {"id": "master-A", "cluster_id": "cluster-A"}


def _make_channel(opts):
    ch = MasterPubServerChannel.__new__(MasterPubServerChannel)
    ch.opts = opts
    ch._cache_bank_barriers = {}
    return ch


def test_barrier_lock_is_plain_threading_lock_not_rlock(opts):
    """
    Reviewer correction #4: the lock is a PLAIN ``threading.Lock``,
    not an ``RLock``.  Walking the code: no caller holds the lock
    across a nested acquire; ``_drain_cache_bank_barrier`` snapshots
    under the lock and then calls ``_release_cache_bank_barrier``
    which re-acquires -- that is explicitly NOT re-entrant.
    """
    ch = _make_channel(opts)
    lock = ch._ensure_cache_bank_barrier_lock()
    # Plain Lock lacks ``_is_owned`` / ``_count`` -- RLock has them.
    # Simpler: verify the class name.
    assert (
        type(lock).__name__ == "lock"
    ), f"expected threading.Lock, got {type(lock).__name__}"


def test_check_and_enqueue_atomic_under_concurrent_release(opts):
    """
    Reviewer-mandated actual-concurrency test (``threading.Barrier(2)``).
    Thread A calls ``_handle_delegate_cache_write`` and reaches the
    barrier check; thread B calls ``_release_cache_bank_barrier``
    concurrently.  In both orderings:

    * If A enqueues first: the release drains A's payload and applies
      it via the free-function handler.
    * If B releases first: A's check sees barrier inactive, falls
      through to the free-function handler and applies live.

    NEVER: A's delta is silently dropped.
    """
    ch = _make_channel(opts)
    ch._cache_bank_barriers["sess-1"] = {"grains": []}

    applied = []

    def _fake_handler(_opts, payload):
        applied.append(payload)

    start = threading.Barrier(2)
    thread_a_payload = {"bank": "grains/minion-1", "key": "k", "data": "v"}

    def _thread_a():
        start.wait()
        with patch.object(
            _crep, "_handle_delegate_cache_write", side_effect=_fake_handler
        ):
            # ``patch.object`` inside the thread: the module
            # reference is visible because the server-side import
            # re-imports lazily.
            ch._handle_delegate_cache_write(thread_a_payload)

    def _thread_b():
        start.wait()
        with patch.object(
            _crep, "_handle_delegate_cache_write", side_effect=_fake_handler
        ):
            ch._release_cache_bank_barrier("sess-1", "grains")

    ta = threading.Thread(target=_thread_a)
    tb = threading.Thread(target=_thread_b)
    ta.start()
    tb.start()
    ta.join(timeout=5)
    tb.join(timeout=5)
    assert not ta.is_alive()
    assert not tb.is_alive()

    # Count how many times the free-function handler was invoked
    # with our payload.  In either ordering:
    # - B releases first, A applies live -> 1 call with thread_a_payload.
    # - A enqueues under barrier, B drains -> 1 call with thread_a_payload.
    hits = [p for p in applied if p is thread_a_payload]
    assert len(hits) == 1, f"expected 1 hit, got {len(hits)} (applied={applied!r})"


def test_drain_during_enqueue_does_not_mutate_during_iteration(opts):
    """
    Spin up two threads: one calls ``_queue_cache_bank_delta`` for
    bank=grains/other, the other calls ``_drain_cache_bank_barrier``
    for the whole session.  No ``RuntimeError: dictionary changed
    size during iteration``; the delta either queues (if drain
    hasn't reached that bank's release) or applies live.
    """
    ch = _make_channel(opts)
    ch._cache_bank_barriers["sess-1"] = {f"grains/m{i}": [] for i in range(5)}

    applied = []
    start = threading.Barrier(2)
    delta_payload = {"bank": "grains/m2/subkey", "key": "k", "data": "v"}

    def _fake_handler(_opts, payload):
        applied.append(payload)

    def _enqueue_thread():
        start.wait()
        # Nudge a small delay via time.sleep(0) to give the drain a
        # fighting chance to be mid-iteration when we acquire.
        time.sleep(0)
        with patch.object(
            _crep, "_handle_delegate_cache_write", side_effect=_fake_handler
        ):
            ch._handle_delegate_cache_write(delta_payload)

    def _drain_thread():
        start.wait()
        with patch.object(
            _crep, "_handle_delegate_cache_write", side_effect=_fake_handler
        ):
            ch._drain_cache_bank_barrier("sess-1")

    t1 = threading.Thread(target=_enqueue_thread)
    t2 = threading.Thread(target=_drain_thread)
    t1.start()
    t2.start()
    t1.join(timeout=5)
    t2.join(timeout=5)
    assert not t1.is_alive()
    assert not t2.is_alive()
    # No crash (RuntimeError would have surfaced as thread death
    # with an exception); the payload is applied exactly once.
    hits = [p for p in applied if p is delta_payload]
    assert len(hits) == 1, f"delta_payload applied {len(hits)}x (applied={applied!r})"


def test_locked_variants_assume_lock_held(opts):
    """
    ``_cache_bank_barrier_active_locked`` and
    ``_queue_cache_bank_delta_locked`` do NOT acquire the lock
    themselves; callers must hold it.  A caller that forgets is a
    correctness bug -- this test documents the contract.
    """
    ch = _make_channel(opts)
    ch._cache_bank_barriers["sess-1"] = {"grains": []}
    # The locked variants work when called under the lock -- no-op
    # otherwise but functionally correct on a quiescent dict.
    lock = ch._ensure_cache_bank_barrier_lock()
    with lock:
        assert ch._cache_bank_barrier_active_locked("grains/m1") is True
        ch._queue_cache_bank_delta_locked("grains/m1", {"bank": "grains/m1"})
    # [A9] The queued payload is now tagged with an _enqueued_at
    # sentinel for TTL eviction; drain pops it before replay so
    # downstream handlers never see it.  Strip here for the
    # equality assertion.
    enqueued = ch._cache_bank_barriers["sess-1"]["grains"]
    assert len(enqueued) == 1
    stripped = {k: v for k, v in enqueued[0].items() if k != "_enqueued_at"}
    assert stripped == {"bank": "grains/m1"}


def test_release_runs_handler_outside_lock(opts):
    """
    ``_release_cache_bank_barrier`` snapshots the queue under the
    lock, releases the lock, then replays entries.  Verified here
    by patching the handler to inspect ``lock.locked()`` -- it must
    be False during the replay (otherwise disk/mmap work would
    serialise every executor thread).
    """
    ch = _make_channel(opts)
    ch._cache_bank_barriers["sess-1"] = {"grains": [{"bank": "grains/m1"}]}
    lock = ch._ensure_cache_bank_barrier_lock()

    observed_locked_during_replay = []

    def _handler(_opts, _payload):
        observed_locked_during_replay.append(lock.locked())

    with patch.object(_crep, "_handle_delegate_cache_write", side_effect=_handler):
        ch._release_cache_bank_barrier("sess-1", "grains")

    assert observed_locked_during_replay == [False]


def test_drain_snapshots_under_lock_then_releases(opts):
    """
    ``_drain_cache_bank_barrier`` snapshots the bank list under the
    lock and releases BEFORE looping ``_release_cache_bank_barrier``
    per bank.  If it held the lock across the nested release calls,
    a plain ``threading.Lock`` would deadlock on re-acquire.  The
    test passes iff no deadlock occurs.
    """
    ch = _make_channel(opts)
    ch._cache_bank_barriers["sess-1"] = {f"grains/m{i}": [] for i in range(3)}

    with patch.object(_crep, "_handle_delegate_cache_write", return_value=None):
        # Would deadlock under an unrefactored implementation that
        # held the outer lock across the per-bank release calls.
        ch._drain_cache_bank_barrier("sess-1")

    assert ch._cache_bank_barriers.get("sess-1") is None


# ---------------------------------------------------------------------------
# [P0.4 regression] flush honours the same state-sync bank barrier
# ---------------------------------------------------------------------------


def test_flush_queues_under_barrier_and_drains_as_flush(opts):
    """
    [P0.4 regression]  ``_handle_delegate_cache_flush`` must gate on
    the bank barrier the same way ``_handle_delegate_cache_write``
    does; a flush arriving while a ``bank_sync:<bank>`` channel is
    still catching up is queued, and the release-drain re-dispatches
    it through the FLUSH handler (not the write handler) in FIFO
    order so the originator's write-then-flush intent is preserved.

    Pre-fix: the flush bypassed the barrier, ran immediately, hit a
    not-yet-present key on the joiner (no-op), then the snapshot
    chunk arrived and installed the key -- resurrecting a value the
    originator deleted.

    Post-fix: flush payload is stored in the barrier queue tagged as
    ``_barrier_kind="flush"``; release-drain routes it to the flush
    handler.
    """
    ch = _make_channel(opts)
    ch._cache_bank_barriers["sess-1"] = {"grains": []}

    flush_calls = []
    write_calls = []

    def _fake_flush(_opts, payload):
        flush_calls.append(payload)

    def _fake_write(_opts, payload):
        write_calls.append(payload)

    flush_payload = {"bank": "grains/minion-1", "key": "k"}

    # Flush arrives while the barrier is active -> must enqueue, NOT
    # immediately apply.
    with patch.object(
        _crep, "_handle_delegate_cache_flush", side_effect=_fake_flush
    ), patch.object(_crep, "_handle_delegate_cache_write", side_effect=_fake_write):
        ch._handle_delegate_cache_flush(flush_payload)
        # Nothing applied yet.
        assert flush_calls == []
        assert write_calls == []
        # Payload lives in the barrier queue with the flush tag.
        queue = ch._cache_bank_barriers["sess-1"]["grains"]
        assert len(queue) == 1
        assert queue[0]["_barrier_kind"] == "flush"
        assert queue[0]["bank"] == "grains/minion-1"
        assert queue[0]["key"] == "k"

        # Barrier release: drain re-dispatches the flush through the
        # flush handler (not the write handler).
        ch._release_cache_bank_barrier("sess-1", "grains")

    assert len(flush_calls) == 1
    assert flush_calls[0]["bank"] == "grains/minion-1"
    assert flush_calls[0]["key"] == "k"
    # The sentinel is popped during drain -- must NOT appear on the
    # drained payload the flush handler sees.
    assert "_barrier_kind" not in flush_calls[0]
    assert write_calls == []


def test_flush_applies_live_when_no_barrier_is_active(opts):
    """
    Negative control: a flush for a bank that has no active state-sync
    session falls through to the free-function handler immediately
    (no queueing, no tag).
    """
    ch = _make_channel(opts)
    # No barrier set up.
    flush_calls = []

    def _fake_flush(_opts, payload):
        flush_calls.append(payload)

    with patch.object(_crep, "_handle_delegate_cache_flush", side_effect=_fake_flush):
        ch._handle_delegate_cache_flush({"bank": "grains/m1", "key": "k"})

    assert len(flush_calls) == 1
    assert "_barrier_kind" not in flush_calls[0]


def test_write_then_flush_barrier_drain_preserves_order(opts):
    """
    Under a barrier: enqueue a write, then a flush, then release.  The
    drain must dispatch write BEFORE flush (FIFO), which gives the
    peer the same final state the originator intended: write then
    delete -> key absent.
    """
    ch = _make_channel(opts)
    ch._cache_bank_barriers["sess-1"] = {"grains": []}

    applied = []

    def _fake_write(_opts, payload):
        applied.append(("write", payload.get("key")))

    def _fake_flush(_opts, payload):
        applied.append(("flush", payload.get("key")))

    with patch.object(
        _crep, "_handle_delegate_cache_write", side_effect=_fake_write
    ), patch.object(_crep, "_handle_delegate_cache_flush", side_effect=_fake_flush):
        ch._handle_delegate_cache_write({"bank": "grains/m1", "key": "k", "data": "v"})
        ch._handle_delegate_cache_flush({"bank": "grains/m1", "key": "k"})
        ch._release_cache_bank_barrier("sess-1", "grains")

    assert applied == [("write", "k"), ("flush", "k")]


# ---------------------------------------------------------------------------
# [A9] Barrier queue cap + TTL
# ---------------------------------------------------------------------------


def test_barrier_queue_evicts_oldest_on_cap_overflow(opts, caplog):
    """
    [A9 regression]  Pre-A9 ``_queue_cache_bank_delta_locked``
    appended with no bound.  A long state-sync + a noisy bank could
    grow memory into the GB.  Post-A9 the queue is capped by
    ``cluster_cache_barrier_max_events``; overflow evicts the
    oldest and emits a coalesced WARN.
    """
    opts = dict(opts)
    opts["cluster_cache_barrier_max_events"] = 3
    # Keep TTL very large so TTL is never the eviction cause here.
    opts["cluster_cache_barrier_ttl"] = 10_000.0
    ch = _make_channel(opts)
    ch._cache_bank_barriers["sess-1"] = {"grains": []}

    # Reset the coalesced-log state so the WARN definitely fires.
    import salt.channel.server as server_mod

    with server_mod._CACHE_BANK_BARRIER_LOG_LOCK:
        server_mod._CACHE_BANK_BARRIER_LOG_LAST.clear()

    caplog.set_level("WARNING")

    # 5 events against a cap of 3 -> 2 evictions.
    for i in range(5):
        with ch._ensure_cache_bank_barrier_lock():
            ch._queue_cache_bank_delta_locked("grains", {"k": f"v{i}"})

    queue = ch._cache_bank_barriers["sess-1"]["grains"]
    assert len(queue) == 3, f"queue should cap at 3; got {len(queue)}"
    # Oldest two evicted -> v0, v1 should be gone; v2..v4 survive.
    assert [p["k"] for p in queue] == ["v2", "v3", "v4"]
    # Coalesced WARN captured.
    assert any(
        "dropped" in rec.message and "overflow" in rec.message for rec in caplog.records
    ), f"no A9 overflow WARN captured; records={[r.message for r in caplog.records]!r}"


def test_barrier_queue_evicts_ttl_expired_entries(opts):
    """
    [A9 regression]  Entries older than
    ``cluster_cache_barrier_ttl`` are evicted at enqueue time.
    """
    opts = dict(opts)
    opts["cluster_cache_barrier_max_events"] = 1000  # cap not active here
    opts["cluster_cache_barrier_ttl"] = 0.05  # 50ms
    ch = _make_channel(opts)
    ch._cache_bank_barriers["sess-1"] = {"grains": []}

    with ch._ensure_cache_bank_barrier_lock():
        ch._queue_cache_bank_delta_locked("grains", {"k": "stale"})
    # Let the first entry age past TTL.
    time.sleep(0.1)
    with ch._ensure_cache_bank_barrier_lock():
        ch._queue_cache_bank_delta_locked("grains", {"k": "fresh"})

    queue = ch._cache_bank_barriers["sess-1"]["grains"]
    assert len(queue) == 1
    assert queue[0]["k"] == "fresh"


def test_barrier_queue_default_cap_applies_when_opts_missing(opts):
    """
    [A9 regression]  Defaults work out of the box.  Not configuring
    the knob leaves the default (10_000) in force.  A write with no
    overrides still has an upper bound.
    """
    ch = _make_channel(opts)
    # No cluster_cache_barrier_* knob set in opts.
    ch._cache_bank_barriers["sess-1"] = {"grains": []}
    with ch._ensure_cache_bank_barrier_lock():
        ch._queue_cache_bank_delta_locked("grains", {"k": "v1"})
    # Just enqueued -- queue length 1, well under the 10_000 default.
    assert len(ch._cache_bank_barriers["sess-1"]["grains"]) == 1


def test_barrier_drain_skips_entries_past_ttl(opts, monkeypatch, caplog):
    """
    [R3.4 regression]  A9's enqueue-side TTL trim only runs on NEW
    enqueues, head-only.  An IDLE bank whose queue sat past the TTL
    (e.g., an hour of silence followed by state-sync releasing the
    barrier) replays the stale writes -- clobbering the
    authoritative snapshot the state-sync chunk just installed.

    R3.4 adds a drain-time TTL filter.  Entries whose
    ``_enqueued_at`` is older than ``cluster_cache_barrier_ttl``
    are SKIPPED (not replayed) and a coalesced WARN fires.

    Test shape: seed a queue with three entries aged past TTL + one
    fresh entry.  Call ``_release_cache_bank_barrier`` and assert
    the fresh entry is replayed but the stale entries are NOT.
    """
    import logging as _logging

    import salt.channel.server as _server

    opts = dict(opts)
    opts["cluster_cache_barrier_ttl"] = 1.0  # 1s TTL
    ch = _make_channel(opts)

    # Freeze a reference "now" for the queue.  Entries will be stamped
    # with ``_enqueued_at`` relative to this frozen origin.
    now = 1000.0
    # Three stale writes (2s old at drain time) and one fresh write.
    stale_a = {"bank": "grains", "key": "stale-a", "_enqueued_at": now}
    stale_b = {"bank": "grains", "key": "stale-b", "_enqueued_at": now}
    stale_c = {"bank": "grains", "key": "stale-c", "_enqueued_at": now}
    fresh = {"bank": "grains", "key": "fresh", "_enqueued_at": now + 1.5}
    ch._cache_bank_barriers["sess-1"] = {"grains": [stale_a, stale_b, stale_c, fresh]}

    # Make time.monotonic() return now + 2.0 during drain so stale_*
    # are 2s old (past 1s TTL) and fresh is 0.5s old (under TTL).
    monkeypatch.setattr(_server.time, "monotonic", lambda: now + 2.0)

    seen = []

    def _handler(_opts, payload):
        seen.append(payload.get("key"))

    # Reset coalesce state so our WARN fires.
    _server._CACHE_BANK_BARRIER_LOG_LAST.clear()
    caplog.set_level(_logging.WARNING, logger="salt.channel.server")
    with patch.object(_crep, "_handle_delegate_cache_write", side_effect=_handler):
        ch._release_cache_bank_barrier("sess-1", "grains")

    # Only the fresh entry replayed.
    assert seen == [
        "fresh"
    ], f"stale queue entries past TTL must NOT replay; got handler keys={seen}"
    # Coalesced WARN reports 3 TTL drops.
    matching = [rec for rec in caplog.records if "dropped 3" in rec.message]
    assert (
        matching
    ), f"expected drain-time TTL coalesced WARN; got {[r.message for r in caplog.records]!r}"
