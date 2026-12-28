"""
Unit tests for the N-way any-replica shed behaviour in
:func:`salt.cluster.migration.perform_shed`.

The shed must:
- replay the per-ring ``RingConfigStateMachine`` to recover the
  committed ``replicas`` factor;
- build the local ``HashRing`` with that replicas value;
- call ``HashRing.owns_any`` (not ``owns``) so a key with
  ``replicas=N>1`` is kept on every replica slot;
- pass ``_already_replicated=True`` on the per-key flushes so the
  stale-copy drop does NOT replicate to the legitimate replicas.
"""

import pytest

from salt.cluster import migration
from salt.cluster.ring import HashRing
from tests.support.mock import MagicMock, patch


@pytest.fixture
def opts():
    return {
        "id": "master-A",
        "cache": "localfs",
        "cachedir": "/tmp/unused",
    }


def _run_shed(
    opts,
    voters,
    replicas,
    primary_bank="data",
    bank_keys=None,
    dry_run=False,
):
    """
    Drive perform_shed with a synthetic replayed state.  Returns the
    (result, cache_mock, hash_ring_builder_mock).
    """
    bank_keys = bank_keys or {}

    from salt.cluster.consensus.raft.log import (  # pylint: disable=import-outside-toplevel
        RING_STATUS_ACTIVE,
    )

    registry_entry = {
        "status": RING_STATUS_ACTIVE,
        "founding_voters": list(voters),
    }

    # Build mocks for all the Raft bits.
    registry_sm = MagicMock()
    registry_sm.get = MagicMock(return_value=registry_entry)
    membership_sm = MagicMock()
    membership_sm.current_voters = MagicMock(return_value=list(voters))
    ring_config_sm = MagicMock()
    ring_config_sm.replicas = replicas

    storage = MagicMock()
    storage.load_log = MagicMock(return_value=[])

    cache = MagicMock(name="Cache")
    cache.list = MagicMock(side_effect=lambda bank: list(bank_keys.get(bank, [])))
    cache.flush = MagicMock()

    # Track every HashRing constructed inside perform_shed.
    constructed = {}

    original_hashring = HashRing

    def ring_factory(*args, **kwargs):
        ring = original_hashring(*args, **kwargs)
        constructed["ring"] = ring
        constructed["replicas_kwarg"] = kwargs.get("replicas")
        return ring

    with patch(
        "salt.cluster.consensus.storage.SaltStorage",
        return_value=storage,
        create=False,
    ), patch(
        "salt.cluster.consensus.raft.log.RingRegistryStateMachine",
        return_value=registry_sm,
        create=False,
    ), patch(
        "salt.cluster.consensus.raft.log.MembershipStateMachine",
        return_value=membership_sm,
        create=False,
    ), patch(
        "salt.cluster.consensus.raft.log.RingConfigStateMachine",
        return_value=ring_config_sm,
        create=False,
    ), patch(
        "salt.cluster.consensus.raft.log.Log",
        MagicMock(),
        create=False,
    ), patch(
        "salt.cache.Cache",
        return_value=cache,
        create=False,
    ), patch(
        "salt.cluster.migration._cluster_node_id",
        return_value="master-A",
    ), patch(
        "salt.cluster.ring.HashRing", side_effect=ring_factory, create=False
    ):
        result = migration.perform_shed(
            opts,
            ring="jobs",
            banks=(primary_bank,),
            subbank_template=None,
            dry_run=dry_run,
        )
    return result, cache, constructed


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


def test_perform_shed_builds_hash_ring_with_replicas_from_config_sm(opts):
    """
    ``perform_shed`` must pass the replayed ``replicas`` factor to
    :class:`HashRing` -- otherwise shed on a ``replicas=2`` ring would
    treat every secondary replica slot as unowned.
    """
    _result, _cache, constructed = _run_shed(
        opts,
        voters=["master-A", "master-B", "master-C"],
        replicas=2,
        bank_keys={"data": []},
    )
    assert constructed["replicas_kwarg"] == 2


def test_perform_shed_keeps_key_when_self_is_any_replica(opts):
    """
    3-node ring with ``replicas=2``: master-A sheds the ``data`` bank
    containing a single key whose replica set is {A, X}.  The key must
    be KEPT on A (it's in the replica set) -- no flush fires.
    """
    nodes = ["master-A", "master-B", "master-C"]
    # Pick a key whose get_replicas(key, 2) contains master-A.
    probe_ring = HashRing(nodes=nodes, replicas=2)
    chosen_key = next(
        k
        for k in (f"minion-{i}" for i in range(500))
        if "master-A" in probe_ring.get_replicas(k)
    )
    result, cache, _ = _run_shed(
        opts,
        voters=nodes,
        replicas=2,
        bank_keys={"data": [chosen_key]},
    )
    assert result["status"] == "ok"
    assert result["kept"] == 1
    assert result["dropped"] == 0
    assert cache.flush.call_count == 0


def test_perform_shed_drops_key_when_self_is_not_in_replicas(opts):
    """
    3-node ring with ``replicas=2``: master-A sheds a bank containing
    a key whose replica set is {B, C} (A is NOT in it).  The key must
    be dropped, and the flush must be called with
    ``_already_replicated=True`` so the stale-copy delete doesn't
    erase the legitimate replicas on B and C.
    """
    nodes = ["master-A", "master-B", "master-C"]
    probe_ring = HashRing(nodes=nodes, replicas=2)
    chosen_key = next(
        k
        for k in (f"minion-{i}" for i in range(500))
        if "master-A" not in probe_ring.get_replicas(k)
    )
    result, cache, _ = _run_shed(
        opts,
        voters=nodes,
        replicas=2,
        bank_keys={"data": [chosen_key]},
    )
    assert result["status"] == "ok"
    assert result["kept"] == 0
    assert result["dropped"] == 1
    assert cache.flush.call_count == 1
    _args, kwargs = cache.flush.call_args
    assert kwargs.get("_already_replicated") is True


def test_perform_shed_replicas_1_matches_primary_only_behaviour(opts):
    """
    Default ``replicas=1``: ``perform_shed`` keeps only the keys whose
    primary owner is master-A.  Backward-compat invariant: a
    pre-N-way cluster sees identical shed behaviour before and after
    this change.
    """
    nodes = ["master-A", "master-B", "master-C"]
    probe_ring = HashRing(nodes=nodes, replicas=1)
    # Two keys: one owned by A primary, one owned by a peer primary.
    key_self = next(
        k
        for k in (f"minion-{i}" for i in range(500))
        if probe_ring.get_owner(k) == "master-A"
    )
    key_other = next(
        k
        for k in (f"minion-{i}" for i in range(500))
        if probe_ring.get_owner(k) != "master-A"
    )
    result, cache, _ = _run_shed(
        opts,
        voters=nodes,
        replicas=1,
        bank_keys={"data": [key_self, key_other]},
    )
    assert result["kept"] == 1
    assert result["dropped"] == 1
    # Only one flush, for the peer-owned key.
    assert cache.flush.call_count == 1
    args, kwargs = cache.flush.call_args
    assert args[0] == "data"
    assert args[1] == key_other
    assert kwargs.get("_already_replicated") is True
