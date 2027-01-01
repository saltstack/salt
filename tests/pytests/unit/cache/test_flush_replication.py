"""
Unit tests for cross-master cache-flush replication at the
:class:`salt.cache.Cache` facade.

Scope:

* ``Cache.flush`` fans the flush out to peers via
  :func:`fire_peer_cache_flush` (replicate mode) or
  :func:`fire_delegate_cache_flush` (ring mode) through the same
  routing table as writes.
* The ``cluster_cache_flush_replication`` opt gates the fan-out
  independently from write fan-out.
* ``_already_replicated=True`` suppresses the fan-out (used by peer
  handler + shed path).
* ``_handle_delegate_cache_flush`` loop-guards, applies locally with
  the already-replicated flag, and does not re-broadcast.
"""

import pytest

import salt.cache
from tests.support.mock import MagicMock, patch

# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def cluster_opts(tmp_path):
    """Opts satisfying the cluster + isolated-FS preconditions."""
    return {
        "id": "master-1",
        "cache": "localfs",
        "memcache_expire_seconds": 0,
        "memcache_max_items": 0,
        "memcache_full_cleanup": False,
        "memcache_debug": False,
        "cachedir": str(tmp_path),
        "cluster_id": "c1",
        "cluster_peers": ["master-2", "master-3"],
        "cluster_isolated_filesystem": True,
        "cluster_cache_flush_replication": True,
        "cluster_cache_routing": {},
        "sock_dir": str(tmp_path),
    }


@pytest.fixture
def non_cluster_opts(tmp_path):
    return {
        "id": "standalone-1",
        "cache": "localfs",
        "memcache_expire_seconds": 0,
        "memcache_max_items": 0,
        "memcache_full_cleanup": False,
        "memcache_debug": False,
        "cachedir": str(tmp_path),
        "cluster_id": None,
        "cluster_peers": [],
        "cluster_isolated_filesystem": False,
        "sock_dir": str(tmp_path),
    }


def _build_cache_with_mocked_driver(opts):
    """Build a Cache whose driver ops are MagicMocks."""
    cache = salt.cache.Cache(opts)
    cache._modules = {
        f"{cache.driver}.store": MagicMock(),
        f"{cache.driver}.fetch": MagicMock(return_value={}),
        f"{cache.driver}.updated": MagicMock(return_value=None),
        f"{cache.driver}.flush": MagicMock(),
        f"{cache.driver}.list": MagicMock(return_value=[]),
    }
    return cache


# ---------------------------------------------------------------------------
# Fan-out: replicate mode
# ---------------------------------------------------------------------------


def test_flush_fans_out_to_peers_by_default(cluster_opts):
    """
    ``cache.flush(bank, key)`` on a clustered isolated-FS master with
    the default routing ("replicate") must call
    ``fire_peer_cache_flush`` exactly once.
    """
    cache = _build_cache_with_mocked_driver(cluster_opts)
    peer_flush = MagicMock(name="fire_peer_cache_flush")
    with patch(
        "salt.cache._cluster_replicator.fire_peer_cache_flush",
        peer_flush,
        create=False,
    ):
        cache.flush("grains", "minion-1")
    assert peer_flush.call_count == 1
    # Driver flush fired exactly once locally.
    assert cache._modules[f"{cache.driver}.flush"].call_count == 1


def test_flush_fans_out_for_bank_wide_drop(cluster_opts):
    """``cache.flush(bank)`` with key=None also replicates."""
    cache = _build_cache_with_mocked_driver(cluster_opts)
    peer_flush = MagicMock(name="fire_peer_cache_flush")
    with patch(
        "salt.cache._cluster_replicator.fire_peer_cache_flush",
        peer_flush,
        create=False,
    ):
        cache.flush("grains")
    assert peer_flush.call_count == 1
    args, _kwargs = peer_flush.call_args
    # fire_peer_cache_flush signature: (opts, bank, key)
    assert args[1] == "grains"
    assert args[2] is None


# ---------------------------------------------------------------------------
# Fan-out: ring mode
# ---------------------------------------------------------------------------


def test_flush_uses_ring_fire_when_bank_routed_to_ring(cluster_opts):
    """
    With ``cluster_cache_routing: {grains: ring}``, a flush calls
    ``fire_delegate_cache_flush`` (which the publish daemon then
    routes to the replica set), not ``fire_peer_cache_flush``.
    """
    cluster_opts["cluster_cache_routing"] = {"grains": "ring"}
    cache = _build_cache_with_mocked_driver(cluster_opts)
    peer_flush = MagicMock(name="fire_peer_cache_flush")
    ring_flush = MagicMock(name="fire_delegate_cache_flush")
    with patch(
        "salt.cache._cluster_replicator.fire_peer_cache_flush",
        peer_flush,
        create=False,
    ), patch(
        "salt.cache._cluster_replicator.fire_delegate_cache_flush",
        ring_flush,
        create=False,
    ):
        cache.flush("grains", "minion-1")
    assert peer_flush.call_count == 0
    assert ring_flush.call_count == 1


# ---------------------------------------------------------------------------
# Config gate: cluster_cache_flush_replication = False
# ---------------------------------------------------------------------------


def test_flush_opt_out_disables_fanout(cluster_opts):
    """
    ``cluster_cache_flush_replication: False`` suppresses fan-out but
    the local driver flush still runs.
    """
    cluster_opts["cluster_cache_flush_replication"] = False
    cache = _build_cache_with_mocked_driver(cluster_opts)
    peer_flush = MagicMock(name="fire_peer_cache_flush")
    with patch(
        "salt.cache._cluster_replicator.fire_peer_cache_flush",
        peer_flush,
        create=False,
    ):
        cache.flush("grains", "minion-1")
    assert peer_flush.call_count == 0
    assert cache._modules[f"{cache.driver}.flush"].call_count == 1


def test_flush_none_routing_mode_skips_fanout(cluster_opts):
    """Per-bank routing = "none" (e.g. cluster/consensus): no fan-out."""
    cluster_opts["cluster_cache_routing"] = {"cluster/consensus": "none"}
    cache = _build_cache_with_mocked_driver(cluster_opts)
    peer_flush = MagicMock()
    ring_flush = MagicMock()
    with patch(
        "salt.cache._cluster_replicator.fire_peer_cache_flush",
        peer_flush,
        create=False,
    ), patch(
        "salt.cache._cluster_replicator.fire_delegate_cache_flush",
        ring_flush,
        create=False,
    ):
        cache.flush("cluster/consensus/foo", "bar")
    assert peer_flush.call_count == 0
    assert ring_flush.call_count == 0


# ---------------------------------------------------------------------------
# Non-cluster / shared-FS: no fan-out
# ---------------------------------------------------------------------------


def test_flush_no_fanout_on_non_cluster_master(non_cluster_opts):
    cache = _build_cache_with_mocked_driver(non_cluster_opts)
    peer_flush = MagicMock()
    with patch(
        "salt.cache._cluster_replicator.fire_peer_cache_flush",
        peer_flush,
        create=False,
    ):
        cache.flush("grains", "minion-1")
    assert peer_flush.call_count == 0


def test_flush_no_fanout_on_shared_fs_cluster(cluster_opts):
    cluster_opts["cluster_isolated_filesystem"] = False
    cache = _build_cache_with_mocked_driver(cluster_opts)
    peer_flush = MagicMock()
    with patch(
        "salt.cache._cluster_replicator.fire_peer_cache_flush",
        peer_flush,
        create=False,
    ):
        cache.flush("grains", "minion-1")
    assert peer_flush.call_count == 0


# ---------------------------------------------------------------------------
# _already_replicated: suppresses fan-out (peer-side + shed path)
# ---------------------------------------------------------------------------


def test_flush_already_replicated_suppresses_fanout(cluster_opts):
    """
    Passing ``_already_replicated=True`` runs the local flush but
    DOES NOT call the fire helpers.  Used by the peer handler (loop
    safety) and the shed path (stale-copy delete must stay local).
    """
    cache = _build_cache_with_mocked_driver(cluster_opts)
    peer_flush = MagicMock()
    with patch(
        "salt.cache._cluster_replicator.fire_peer_cache_flush",
        peer_flush,
        create=False,
    ):
        cache.flush("grains", "minion-1", _already_replicated=True)
    assert peer_flush.call_count == 0
    assert cache._modules[f"{cache.driver}.flush"].call_count == 1


# ---------------------------------------------------------------------------
# Peer-side handler
# ---------------------------------------------------------------------------


def _import_flush_handler():
    import salt.cache._cluster_replicator as replicator  # pylint: disable=no-name-in-module,import-error

    return replicator._handle_delegate_cache_flush


def test_handle_delegate_cache_flush_loop_guard(cluster_opts):
    """
    Peer handler drops events whose ``originating_master`` matches
    this master's ``opts["id"]`` -- bus echo must not re-flush.
    """
    handler = _import_flush_handler()
    cache_flush = MagicMock(name="cache.flush")
    payload = {
        "bank": "grains",
        "key": "minion-1",
        "originating_master": cluster_opts["id"],
    }
    with patch("salt.cache.Cache.flush", cache_flush):
        applied = handler(cluster_opts, payload)
    assert applied is False
    assert cache_flush.call_count == 0


def test_handle_delegate_cache_flush_applies_with_already_replicated(cluster_opts):
    """
    Foreign flush event applies locally with
    ``_already_replicated=True`` so the recursive Cache.flush does
    NOT re-broadcast.
    """
    handler = _import_flush_handler()
    cache_flush = MagicMock(name="cache.flush")
    payload = {
        "bank": "grains",
        "key": "minion-1",
        "originating_master": "master-2",
    }
    with patch("salt.cache.Cache.flush", cache_flush):
        applied = handler(cluster_opts, payload)
    assert applied is True
    assert cache_flush.call_count == 1
    _args, kwargs = cache_flush.call_args
    assert kwargs.get("_already_replicated") is True


def test_handle_delegate_cache_flush_missing_bank_drops(cluster_opts):
    handler = _import_flush_handler()
    cache_flush = MagicMock(name="cache.flush")
    payload = {"originating_master": "master-2"}  # no bank
    with patch("salt.cache.Cache.flush", cache_flush):
        applied = handler(cluster_opts, payload)
    assert applied is False
    assert cache_flush.call_count == 0


# ---------------------------------------------------------------------------
# [P1.2] Outbound knob matrix + inbound opt-out
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "cache_repl,flush_repl,expect_fanout",
    [
        (True, True, True),
        (True, False, False),
        # write replication OFF -> flush replication ALSO off, regardless
        # of the flush knob's value.  Flipping only the flush knob while
        # leaving writes disabled produced the silent-empty-peer
        # scenario (A's writes stay local, A's flushes still reach B/C
        # and delete legitimate copies).
        (False, True, False),
        (False, False, False),
    ],
    ids=[
        "cache=T_flush=T_fanout",
        "cache=T_flush=F_suppressed",
        "cache=F_flush=T_suppressed",
        "cache=F_flush=F_suppressed",
    ],
)
def test_flush_outbound_knob_matrix(
    cluster_opts, cache_repl, flush_repl, expect_fanout
):
    """
    [P1.2 regression] The outbound ``_maybe_replicate_flush`` gate
    must honour BOTH ``cluster_cache_replication`` and
    ``cluster_cache_flush_replication``.  If either is False the
    fan-out is suppressed -- the two knobs are coupled, not
    independent.
    """
    cluster_opts["cluster_cache_replication"] = cache_repl
    cluster_opts["cluster_cache_flush_replication"] = flush_repl
    cache = _build_cache_with_mocked_driver(cluster_opts)
    peer_flush = MagicMock(name="fire_peer_cache_flush")
    with patch(
        "salt.cache._cluster_replicator.fire_peer_cache_flush",
        peer_flush,
        create=False,
    ):
        cache.flush("grains", "minion-1")
    if expect_fanout:
        assert peer_flush.call_count == 1
    else:
        assert peer_flush.call_count == 0
    # Local driver flush always runs regardless of the knob matrix.
    assert cache._modules[f"{cache.driver}.flush"].call_count == 1


def test_handle_delegate_cache_flush_drops_when_local_flush_replication_disabled(
    cluster_opts,
):
    """
    [P1.2 regression]  Inbound opt-out: if this master has
    ``cluster_cache_flush_replication=False``, peer-originated flushes
    must be dropped.  Pre-fix the handler only honoured the
    originator-side opt -- a peer that set the opt to False would
    still have its local cache mutated by any peer that had the opt
    default-True.
    """
    cluster_opts["cluster_cache_flush_replication"] = False
    handler = _import_flush_handler()
    cache_flush = MagicMock(name="cache.flush")
    payload = {
        "bank": "grains",
        "key": "minion-1",
        "originating_master": "master-2",
    }
    with patch("salt.cache.Cache.flush", cache_flush):
        applied = handler(cluster_opts, payload)
    assert applied is False
    assert cache_flush.call_count == 0


def test_handle_delegate_cache_flush_drops_when_local_cache_replication_disabled(
    cluster_opts,
):
    """
    [P1.2 regression]  Inbound opt-out: a master with
    ``cluster_cache_replication=False`` also drops incoming flushes
    even if ``cluster_cache_flush_replication`` is True (default).
    """
    cluster_opts["cluster_cache_replication"] = False
    handler = _import_flush_handler()
    cache_flush = MagicMock(name="cache.flush")
    payload = {
        "bank": "grains",
        "key": "minion-1",
        "originating_master": "master-2",
    }
    with patch("salt.cache.Cache.flush", cache_flush):
        applied = handler(cluster_opts, payload)
    assert applied is False
    assert cache_flush.call_count == 0


# ---------------------------------------------------------------------------
# [A3] Peer-side WRITE handler symmetry with the flush gate
# ---------------------------------------------------------------------------


def _import_write_handler():
    import salt.cache._cluster_replicator as replicator  # pylint: disable=no-name-in-module,import-error

    return replicator._handle_delegate_cache_write


def test_handle_delegate_cache_write_drops_when_local_cache_replication_disabled(
    cluster_opts,
):
    """
    [A3 regression]  P1.2 added an inbound FLUSH gate on
    ``cluster_cache_replication=False``; the inbound WRITE handler
    had no mirror.  So an operator who set ``cluster_cache_replication=False``
    on master-C expecting "no peer cross-traffic mutates local cache
    state" still had peer writes land -- only peer flushes bounced.
    A3 closes the asymmetry: a local False on this knob drops peer
    writes too, matching flush-side behaviour.
    """
    cluster_opts["cluster_cache_replication"] = False
    handler = _import_write_handler()
    cache_store = MagicMock(name="cache.store")
    payload = {
        "bank": "grains",
        "key": "minion-1",
        "data": {"foo": "bar"},
        "originating_master": "master-2",
    }
    with patch("salt.cache.Cache.store", cache_store):
        applied = handler(cluster_opts, payload)
    assert applied is False
    # No local driver mutation.
    assert cache_store.call_count == 0


def test_handle_delegate_cache_write_applies_when_replication_enabled(cluster_opts):
    """
    [A3 negative control]  With the knob at its default (True), peer
    writes still apply.  Ensures the A3 gate is False-only, not an
    unconditional drop.
    """
    # Explicit, matches the shipped default.
    cluster_opts["cluster_cache_replication"] = True
    handler = _import_write_handler()
    cache_store = MagicMock(name="cache.store")
    payload = {
        "bank": "grains",
        "key": "minion-1",
        "data": {"foo": "bar"},
        "originating_master": "master-2",
    }
    with patch("salt.cache.Cache.store", cache_store):
        applied = handler(cluster_opts, payload)
    assert applied is True
    assert cache_store.call_count == 1
