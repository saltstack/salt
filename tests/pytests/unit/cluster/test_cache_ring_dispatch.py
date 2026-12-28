"""
Unit tests for the cache-write ring dispatch in
:meth:`salt.channel.server.MasterPubServerChannel._run_delegate_cache_write_ring`.

The dispatcher consults :meth:`HashRing.get_replicas` for every
(bank, key) and publishes the delegate-write event to every replica
other than ``self_node``.  Default ``replicas=1`` collapses to the
historical 1-of-N behaviour (``get_replicas(key, 1) ==
[get_owner(key)]``); ``replicas=N>1`` fans out to every non-self
replica.
"""

import pytest

import salt.cache._cluster_replicator
import salt.channel.server
from salt.cluster.ring import HashRing
from tests.support.mock import AsyncMock, MagicMock, patch

# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def opts():
    """Minimal opts for a clustered master."""
    return {
        "id": "master-A",
        "cluster_id": "cluster-A",
        "cluster_peers": ["master-B", "master-C"],
    }


def _make_channel(opts):
    """
    Build a stripped-down ``MasterPubServerChannel`` for the ring
    dispatch tests.  Same ``__new__`` pattern used by
    ``test_cache_bank_barrier_lock`` / ``test_cluster_discover_retry``.
    """
    ch = salt.channel.server.MasterPubServerChannel.__new__(
        salt.channel.server.MasterPubServerChannel
    )
    ch.opts = opts
    # ``_run_delegate_cache_write_ring`` only touches ``self.opts`` +
    # ``self.publish_cache_write``; nothing else needs to be stubbed.
    ch.publish_cache_write = AsyncMock(name="publish_cache_write")
    return ch


def _make_ring_with_spied_methods(nodes, replicas=1):
    """
    Build a real :class:`HashRing` populated with ``nodes``, then wrap
    ``get_owner`` and ``get_replicas`` with ``MagicMock`` side_effects
    so test assertions can observe which one the dispatch calls.
    """
    ring = HashRing(nodes=nodes, replicas=replicas)
    real_get_owner = ring.get_owner
    real_get_replicas = ring.get_replicas
    ring.get_owner = MagicMock(
        name="get_owner",
        side_effect=real_get_owner,
    )
    ring.get_replicas = MagicMock(
        name="get_replicas",
        side_effect=real_get_replicas,
    )
    return ring


# ---------------------------------------------------------------------------
# replicas=1 default: dispatcher calls get_replicas and collapses to 1-of-N
# ---------------------------------------------------------------------------


async def test_ring_dispatch_single_item_replicas_1_publishes_to_primary_only(opts):
    """
    Default ``replicas=1`` on the ring: the dispatcher calls
    ``get_replicas`` exactly once, and publishes to the single
    non-self replica (== the primary owner).  Behaviour-identical to
    the pre-N-way path.
    """
    channel = _make_channel(opts)
    ring = _make_ring_with_spied_methods(
        ["master-A", "master-B", "master-C"], replicas=1
    )
    # Pick a key whose primary owner is not master-A so a publish
    # fires (self-owned keys early-return without any publish).
    real_get_replicas = ring.get_replicas.side_effect
    chosen_key = None
    primary = None
    for candidate in [f"minion-{i}" for i in range(50)]:
        rep = real_get_replicas(candidate)
        if rep and rep[0] != "master-A":
            chosen_key = candidate
            primary = rep[0]
            break
    assert chosen_key is not None
    ring.get_replicas.reset_mock()

    payload = {
        "bank": "grains",
        "key": chosen_key,
        "data": {"env": "prod"},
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

    assert ring.get_replicas.call_count == 1
    assert channel.publish_cache_write.await_count == 1
    _, kwargs = channel.publish_cache_write.await_args
    assert kwargs.get("target_master") == primary


# ---------------------------------------------------------------------------
# replicas=2: one publish per non-self replica
# ---------------------------------------------------------------------------


async def test_ring_dispatch_single_item_replicas_2_publishes_to_both_peers(opts):
    """
    ``replicas=2`` on a 3-node ring, key hashes so primary != self:
    dispatcher publishes exactly 2 events -- one to each non-self
    replica -- with distinct ``target_master`` values matching the
    non-self members of ``get_replicas(key)``.
    """
    channel = _make_channel(opts)
    nodes = ["master-A", "master-B", "master-C"]
    ring = _make_ring_with_spied_methods(nodes, replicas=2)

    real_get_replicas = ring.get_replicas.side_effect
    # Find a key whose replica set contains two peers (A not primary):
    chosen_key = None
    expected_targets = None
    for candidate in [f"minion-{i}" for i in range(200)]:
        rep = real_get_replicas(candidate)
        if len(rep) == 2 and "master-A" not in rep:
            chosen_key = candidate
            expected_targets = set(rep)
            break
    assert chosen_key is not None, "couldn't find a key whose replica set excludes A"
    ring.get_replicas.reset_mock()

    payload = {
        "bank": "grains",
        "key": chosen_key,
        "data": {"env": "prod"},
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

    assert channel.publish_cache_write.await_count == 2
    got_targets = {
        call.kwargs.get("target_master")
        for call in channel.publish_cache_write.await_args_list
    }
    assert got_targets == expected_targets


async def test_ring_dispatch_single_item_replicas_2_self_in_set_skips_self(opts):
    """
    ``replicas=2``, self is one of the two replicas: the dispatcher
    publishes to the OTHER replica only (self-in-set never fans out
    to itself; the originator already applied locally).
    """
    channel = _make_channel(opts)
    nodes = ["master-A", "master-B", "master-C"]
    ring = _make_ring_with_spied_methods(nodes, replicas=2)

    real_get_replicas = ring.get_replicas.side_effect
    chosen_key = None
    expected_peer = None
    for candidate in [f"minion-{i}" for i in range(200)]:
        rep = real_get_replicas(candidate)
        if len(rep) == 2 and "master-A" in rep:
            chosen_key = candidate
            expected_peer = next(n for n in rep if n != "master-A")
            break
    assert chosen_key is not None

    payload = {
        "bank": "grains",
        "key": chosen_key,
        "data": {"env": "prod"},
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
    assert kwargs.get("target_master") == expected_peer


# ---------------------------------------------------------------------------
# Batched dispatch: partition by replica-set, one publish per non-self replica
# ---------------------------------------------------------------------------


async def test_ring_dispatch_batched_replicas_2_partitions_by_replica_set(opts):
    """
    Batched ``replicas=2`` dispatch: items sharing the same
    ``frozenset(replicas)`` travel together; the dispatcher issues one
    publish per (non-self replica, replica-set) pair.

    On a 4-node ring there are up to 4 pair-sets excluding self --
    find two distinct ones and assert each produces the right number
    of non-self publishes.
    """
    opts4 = {
        "id": "master-A",
        "cluster_id": "cluster-A",
        "cluster_peers": ["master-B", "master-C", "master-D"],
    }
    channel = _make_channel(opts4)
    nodes = ["master-A", "master-B", "master-C", "master-D"]
    ring = _make_ring_with_spied_methods(nodes, replicas=2)
    real_get_replicas = ring.get_replicas.side_effect

    # Two distinct pair-sets that both EXCLUDE master-A -> each
    # produces 2 non-self publishes.
    keys_by_set = {}
    for candidate in [f"minion-{i}" for i in range(1000)]:
        rep = real_get_replicas(candidate)
        if len(rep) == 2 and "master-A" not in rep:
            fs = frozenset(rep)
            if fs not in keys_by_set:
                keys_by_set[fs] = candidate
            if len(keys_by_set) == 2:
                break
    assert len(keys_by_set) == 2, "need two distinct replica sets excluding A"
    pairs = [(k, {"v": k}) for k in keys_by_set.values()]
    expected_publishes = sum(
        len([r for r in fs if r != "master-A"]) for fs in keys_by_set
    )

    payload = {
        "bank": "grains",
        "items": [[k, d] for k, d in pairs],
        "expires": None,
        "originating_master": "master-A",
        "write_kind": "ring",
        "batch": True,
    }

    with patch(
        "salt.cache._cluster_replicator._get_resource_index_ring",
        return_value=ring,
    ), patch(
        "salt.cluster.node_id",
        return_value="master-A",
    ):
        await channel._run_delegate_cache_write_ring(payload, batched=True)

    assert channel.publish_cache_write.await_count == expected_publishes
    # Every publish must target a non-self peer.
    for call in channel.publish_cache_write.await_args_list:
        tm = call.kwargs.get("target_master")
        assert tm in {"master-B", "master-C", "master-D"}
        assert tm != "master-A"


async def test_ring_dispatch_batched_replicas_2_self_in_set_fans_out_to_others(opts):
    """
    Batched dispatch, ``replicas=2``, some items' replica set contains
    self: the dispatcher still fans out to the OTHER replicas of those
    items (self-in-set does NOT short-circuit the whole item).
    """
    channel = _make_channel(opts)
    nodes = ["master-A", "master-B", "master-C"]
    ring = _make_ring_with_spied_methods(nodes, replicas=2)
    real_get_replicas = ring.get_replicas.side_effect

    # Find a key whose replica set includes self -> self is dropped
    # from the publish set but the OTHER replica still gets a batch.
    chosen_key = None
    expected_peer = None
    for candidate in [f"minion-{i}" for i in range(200)]:
        rep = real_get_replicas(candidate)
        if len(rep) == 2 and "master-A" in rep:
            chosen_key = candidate
            expected_peer = next(n for n in rep if n != "master-A")
            break
    assert chosen_key is not None

    payload = {
        "bank": "grains",
        "items": [[chosen_key, {"v": 1}]],
        "expires": None,
        "originating_master": "master-A",
        "write_kind": "ring",
        "batch": True,
    }

    with patch(
        "salt.cache._cluster_replicator._get_resource_index_ring",
        return_value=ring,
    ), patch(
        "salt.cluster.node_id",
        return_value="master-A",
    ):
        await channel._run_delegate_cache_write_ring(payload, batched=True)

    assert channel.publish_cache_write.await_count == 1
    _, kwargs = channel.publish_cache_write.await_args
    assert kwargs.get("target_master") == expected_peer


# ---------------------------------------------------------------------------
# Negative-safety: empty ring falls back to broadcast
# ---------------------------------------------------------------------------


async def test_ring_dispatch_empty_ring_broadcasts(opts):
    """
    Empty ring (``ring.nodes() == []``): dispatch falls back to
    broadcast via ``publish_cache_write(...)`` with no
    ``target_master``.  No ring lookup is performed.
    """
    channel = _make_channel(opts)
    empty_ring = HashRing()
    empty_ring.get_replicas = MagicMock(name="get_replicas")

    payload = {
        "bank": "grains",
        "key": "minion-1",
        "data": {"env": "prod"},
        "expires": None,
        "originating_master": "master-A",
        "write_kind": "ring",
    }

    with patch(
        "salt.cache._cluster_replicator._get_resource_index_ring",
        return_value=empty_ring,
    ):
        await channel._run_delegate_cache_write_ring(payload, batched=False)

    assert empty_ring.get_replicas.call_count == 0
    assert channel.publish_cache_write.await_count == 1
    _, kwargs = channel.publish_cache_write.await_args
    assert "target_master" not in kwargs


# ---------------------------------------------------------------------------
# Batched ring dispatch: one bad item must NOT kill the whole batch
# [P2.1 regression]
# ---------------------------------------------------------------------------


async def test_batched_ring_dispatch_skips_item_that_raises_get_replicas(opts):
    """
    [P2.1 regression]  The batched dispatcher wraps pair-unpack in
    try/except but used to NOT wrap the ``ring.get_replicas(key)``
    call -- a single key that raised (e.g., ``None`` hashing, any
    unhashable) would propagate out of the loop and kill the whole
    batch's fan-out.  Fix: skip the bad item, keep going.
    """
    opts4 = dict(opts)
    channel = _make_channel(opts4)
    nodes = ["master-A", "master-B", "master-C"]
    ring = _make_ring_with_spied_methods(nodes, replicas=2)

    real_get_replicas = ring.get_replicas.side_effect

    def _flaky_get_replicas(key):
        if key == "bad-key":
            raise TypeError("simulated: xxhash cannot buffer this key")
        return real_get_replicas(key)

    ring.get_replicas = MagicMock(side_effect=_flaky_get_replicas)

    # One normal key + one bad key in the batch.  Find a normal key
    # whose replica set excludes self so we get a verifiable publish.
    good_key = None
    for candidate in [f"minion-{i}" for i in range(500)]:
        rep = real_get_replicas(candidate)
        if "master-A" not in rep:
            good_key = candidate
            break
    assert good_key is not None

    payload = {
        "bank": "grains",
        "items": [["bad-key", {"v": "bad"}], [good_key, {"v": "good"}]],
        "expires": None,
        "originating_master": "master-A",
        "write_kind": "ring",
        "batch": True,
    }

    with patch(
        "salt.cache._cluster_replicator._get_resource_index_ring",
        return_value=ring,
    ), patch(
        "salt.cluster.node_id",
        return_value="master-A",
    ):
        # Must not raise despite the bad item.
        await channel._run_delegate_cache_write_ring(payload, batched=True)

    # The good key's fan-out happened -- at least one publish fired.
    assert channel.publish_cache_write.await_count >= 1
    # Every publish batch must contain ONLY the good key (bad-key was
    # skipped, not partially-batched).
    for call in channel.publish_cache_write.await_args_list:
        kwargs = call.kwargs
        batch_items = kwargs.get("batch_items") or []
        for pair in batch_items:
            assert pair[0] == good_key, f"bad-key leaked into a batch: {batch_items!r}"


# ---------------------------------------------------------------------------
# Flush ring dispatch: bank-wide (key=None) must broadcast, not TypeError
# [P0.1 regression]
# ---------------------------------------------------------------------------


async def test_flush_ring_dispatch_bank_wide_broadcasts(opts):
    """
    Bank-wide flush (``key=None``) under ring routing must broadcast to
    every peer, not raise TypeError.

    Pre-fix: ``_run_delegate_cache_flush_ring`` called
    ``ring.get_replicas(None)`` which raised TypeError inside a
    fire-and-forget task; the flush silently died.

    Post-fix: the ``key is None`` branch publishes a
    ``publish_cache_flush`` with no ``target_master`` BEFORE any ring
    lookup -- mirrors the empty-ring fallback shape so every ring
    member drops its slice of the bank.
    """
    channel = salt.channel.server.MasterPubServerChannel.__new__(
        salt.channel.server.MasterPubServerChannel
    )
    channel.opts = opts
    channel.publish_cache_flush = AsyncMock(name="publish_cache_flush")

    # Populate a real ring so the test proves the bank-wide branch
    # runs BEFORE any ring lookup (get_replicas would TypeError on
    # None).
    ring = _make_ring_with_spied_methods(
        ["master-A", "master-B", "master-C"], replicas=2
    )

    payload = {
        "bank": "grains",
        "key": None,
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
        await channel._run_delegate_cache_flush_ring(payload)

    # One broadcast publish, no ring lookup.
    assert channel.publish_cache_flush.await_count == 1
    call = channel.publish_cache_flush.await_args
    # positional (bank, key, originating_master); target_master NOT set.
    args, kwargs = call
    assert args == ("grains", None, "master-A")
    assert "target_master" not in kwargs
    # The fix must NOT call get_replicas for the bank-wide path.
    assert ring.get_replicas.call_count == 0


async def test_flush_ring_dispatch_bank_wide_logs_info(opts, caplog):
    """
    [A14 regression]  Bank-wide flush under ring routing now
    broadcasts via publish_cache_flush -- a high-impact operation
    (drops every peer's local slice of the bank) that previously
    fired silently.  A14 adds an INFO log so operators see the
    cross-cluster eviction when it happens.
    """
    caplog.set_level("INFO")

    channel = salt.channel.server.MasterPubServerChannel.__new__(
        salt.channel.server.MasterPubServerChannel
    )
    channel.opts = opts
    channel.publish_cache_flush = AsyncMock(name="publish_cache_flush")
    ring = _make_ring_with_spied_methods(
        ["master-A", "master-B", "master-C"], replicas=2
    )
    payload = {
        "bank": "grains",
        "key": None,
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
        await channel._run_delegate_cache_flush_ring(payload)

    assert any(
        "bank-wide flush" in rec.message
        and "broadcasting" in rec.message
        and "'grains'" in rec.message
        for rec in caplog.records
    ), f"no A14 INFO captured; records={[r.message for r in caplog.records]!r}"
