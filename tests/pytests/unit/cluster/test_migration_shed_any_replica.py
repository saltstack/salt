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


def test_perform_shed_decodes_bytes_log_entries(opts):
    """
    [A7 regression]  ``LogEntry.cmd`` is typed as ``bytes`` in the
    raft.log module; a round-tripped snapshot can legitimately carry
    a bytes-JSON payload.  The service's
    ``_seed_membership_from_log`` already defensively decodes; the
    shed replay did NOT, so a bytes entry in either the cluster log
    or the ring log silently fed the raw bytes to the state
    machine's ``apply`` method.  RingRegistryStateMachine /
    RingConfigStateMachine early-return on non-dict (log.debug) and
    MembershipStateMachine's ``list(cmd)`` turns a bytes blob into
    ``list[int]``.

    A7 mirrors the service's decode so a bytes entry is applied as a
    decoded dict and committed state is honoured.
    """
    import json as _json

    from salt.cluster.consensus.raft.log import (  # pylint: disable=import-outside-toplevel
        RING_STATUS_ACTIVE,
        LogEntry,
        LogEntryType,
    )

    voters = ["master-A", "master-B", "master-C"]

    registry_dict = {
        "ring_id": "jobs",
        "founding_voters": list(voters),
        "status": RING_STATUS_ACTIVE,
    }
    ring_config_dict = {"replicas": 3, "members": "voters"}
    config_dict = {"voters": list(voters), "learners": []}

    cluster_log_entries = [
        # Bytes-encoded RING_REGISTRY entry.
        LogEntry(
            term=1,
            index=1,
            cmd=_json.dumps(registry_dict).encode("utf-8"),
            type=LogEntryType.RING_REGISTRY,
        ),
    ]
    ring_log_entries = [
        # Bytes-encoded CONFIG entry.
        LogEntry(
            term=1,
            index=1,
            cmd=_json.dumps(config_dict).encode("utf-8"),
            type=LogEntryType.CONFIG,
        ),
        # Bytes-encoded RING_CONFIG entry.
        LogEntry(
            term=1,
            index=2,
            cmd=_json.dumps(ring_config_dict).encode("utf-8"),
            type=LogEntryType.RING_CONFIG,
        ),
    ]

    cluster_storage = MagicMock(name="cluster_storage")
    cluster_storage.load_log = MagicMock(return_value=cluster_log_entries)
    cluster_storage.load_state = MagicMock(return_value={"commit_index": 1})
    ring_storage = MagicMock(name="ring_storage")
    ring_storage.load_log = MagicMock(return_value=ring_log_entries)
    ring_storage.load_state = MagicMock(return_value={"commit_index": 2})

    def storage_factory(_node_id, _opts, ring_id):
        return cluster_storage if ring_id == "cluster" else ring_storage

    registry_applied_cmds = []
    membership_applied_cmds = []
    ring_config_applied_cmds = []

    registry_sm = MagicMock()
    registry_sm.apply = MagicMock(
        side_effect=lambda cmd, index: registry_applied_cmds.append(cmd)
    )
    registry_sm.get = MagicMock(
        return_value={
            "status": RING_STATUS_ACTIVE,
            "founding_voters": list(voters),
        }
    )
    membership_sm = MagicMock()
    membership_sm.apply = MagicMock(
        side_effect=lambda cmd, index: membership_applied_cmds.append(cmd)
    )
    membership_sm.current_voters = MagicMock(return_value=list(voters))
    ring_config_sm = MagicMock()
    ring_config_sm.apply = MagicMock(
        side_effect=lambda cmd, index: ring_config_applied_cmds.append(cmd)
    )
    ring_config_sm.replicas = 3

    cache = MagicMock(name="Cache")
    cache.list = MagicMock(return_value=[])

    with patch(
        "salt.cluster.consensus.storage.SaltStorage",
        side_effect=storage_factory,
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
    ):
        result = migration.perform_shed(
            opts,
            ring="jobs",
            banks=("data",),
            subbank_template=None,
        )

    assert result["status"] == "ok"
    # Every SM saw the DECODED dict, not the raw bytes.
    assert registry_applied_cmds == [registry_dict], (
        f"RingRegistryStateMachine should receive decoded dict, got "
        f"{registry_applied_cmds!r}"
    )
    assert membership_applied_cmds == [config_dict]
    assert ring_config_applied_cmds == [ring_config_dict]


def test_perform_shed_bounds_log_replay_by_commit_index(opts):
    """
    [P0.2 regression] ``perform_shed`` must NOT apply uncommitted log
    entries to the registry / membership / ring-config state machines.

    Scenario: the ring storage persists 3 entries at indices 1, 2, 3
    but ``load_state`` reports ``commit_index=2`` -- entry 3 is
    persisted but never committed (e.g., leader crashed post-fsync
    pre-commit-broadcast).  The shed MUST replay 1 and 2, skip 3.
    Applying 3 would feed an unauthoritative RING_CONFIG into the
    state machine and build an incorrect ``HashRing`` -- with
    ``replicas`` either too high (keep ghost copies) or too low
    (evict legitimate replicas).  See
    :meth:`salt.cluster.consensus.service.RaftService._seed_membership_from_log`
    for the mirror of this guard on the Raft-side bootstrap.
    """
    from salt.cluster.consensus.raft.log import (  # pylint: disable=import-outside-toplevel
        RING_STATUS_ACTIVE,
        LogEntry,
        LogEntryType,
    )

    voters = ["master-A", "master-B", "master-C"]
    cluster_commit_index = 2
    ring_commit_index = 2

    # Three entries each on the cluster log and the ring log.  Indices
    # 1 and 2 are committed; index 3 is uncommitted ("ghost") and must
    # be skipped.  cmd payloads are opaque -- the SMs are mocked below
    # and simply record the indices they see.
    cluster_log_entries = [
        LogEntry(term=1, index=1, cmd={}, type=LogEntryType.RING_REGISTRY),
        LogEntry(term=1, index=2, cmd={}, type=LogEntryType.RING_REGISTRY),
        LogEntry(term=1, index=3, cmd={}, type=LogEntryType.RING_REGISTRY),
    ]
    ring_log_entries = [
        LogEntry(term=1, index=1, cmd={}, type=LogEntryType.CONFIG),
        LogEntry(term=1, index=2, cmd={}, type=LogEntryType.RING_CONFIG),
        # Uncommitted ghost: applying this would silently feed stale
        # ring-config into the SM.
        LogEntry(term=1, index=3, cmd={}, type=LogEntryType.RING_CONFIG),
    ]

    # Separate storage mocks for the cluster and ring replays so each
    # reports its own log + commit_index.
    cluster_storage = MagicMock(name="cluster_storage")
    cluster_storage.load_log = MagicMock(return_value=cluster_log_entries)
    cluster_storage.load_state = MagicMock(
        return_value={"commit_index": cluster_commit_index}
    )
    ring_storage = MagicMock(name="ring_storage")
    ring_storage.load_log = MagicMock(return_value=ring_log_entries)
    ring_storage.load_state = MagicMock(
        return_value={"commit_index": ring_commit_index}
    )

    # Storage factory: 'cluster' ring_id gets the cluster mock, the
    # ring_id='jobs' call gets the ring-specific mock.
    def storage_factory(node_id, _opts, ring_id):
        if ring_id == "cluster":
            return cluster_storage
        return ring_storage

    # Track which indices each SM's apply receives so we can assert the
    # commit-bound filter actually runs.
    registry_applied_indices = []
    membership_applied_indices = []
    ring_config_applied_indices = []

    registry_sm = MagicMock()
    registry_sm.apply = MagicMock(
        side_effect=lambda cmd, index: registry_applied_indices.append(index)
    )
    registry_sm.get = MagicMock(
        return_value={
            "status": RING_STATUS_ACTIVE,
            "founding_voters": list(voters),
        }
    )
    membership_sm = MagicMock()
    membership_sm.apply = MagicMock(
        side_effect=lambda cmd, index: membership_applied_indices.append(index)
    )
    membership_sm.current_voters = MagicMock(return_value=list(voters))
    ring_config_sm = MagicMock()
    ring_config_sm.apply = MagicMock(
        side_effect=lambda cmd, index: ring_config_applied_indices.append(index)
    )
    ring_config_sm.replicas = 2

    cache = MagicMock(name="Cache")
    cache.list = MagicMock(return_value=[])

    with patch(
        "salt.cluster.consensus.storage.SaltStorage",
        side_effect=storage_factory,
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
    ):
        result = migration.perform_shed(
            opts,
            ring="jobs",
            banks=("data",),
            subbank_template=None,
        )

    # Shed completed.
    assert result["status"] == "ok"

    # Core assertion: index 3 (uncommitted) is NOT applied anywhere.
    assert 3 not in registry_applied_indices, (
        "uncommitted RING_REGISTRY entry at index 3 was applied to the "
        "state machine; perform_shed must bound replay by commit_index"
    )
    assert 3 not in membership_applied_indices, (
        "uncommitted CONFIG entry at index 3 was applied to the "
        "membership state machine; perform_shed must bound replay by "
        "commit_index"
    )
    assert 3 not in ring_config_applied_indices, (
        "uncommitted RING_CONFIG entry at index 3 was applied to the "
        "ring-config state machine; perform_shed must bound replay by "
        "commit_index"
    )
    # Committed indices 1 and 2 DID get through (positive-side assertion).
    assert registry_applied_indices == [1, 2]
    assert membership_applied_indices == [1]
    assert ring_config_applied_indices == [2]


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
