"""
Multi-ring migration helpers shared between the runner subprocess
and the publish daemon.

Both surfaces need the same "drop unowned keys" logic:

* ``salt.runners.cluster.shed_unowned`` runs it from the operator's
  ``salt-run`` invocation.
* ``salt.channel.server.MasterPubServerChannel`` runs it on the
  daemon side when a peer's ``cluster/peer/shed-request`` event
  arrives (the fan-out path triggered by
  ``cluster.shed_unowned_all``).

Centralising the implementation here avoids the runner and the
daemon drifting apart on bank layout, cascade rules, or storage
replay quirks.  Both call sites pass their own ``__opts__`` dict in
explicitly so the helper has no loader dependency.
"""

import logging
import os
import time

from salt.cluster import node_id as _cluster_node_id

log = logging.getLogger(__name__)


SHED_STATUS_FILENAME = "cluster-shed-status.json"


def _decode_log_cmd(cmd):
    """
    [A7] Mirror the bytes-cmd decode shape used by
    :meth:`salt.cluster.consensus.service.RaftService._seed_membership_from_log`.

    LogEntry's ``cmd`` is typed as ``bytes`` in
    ``salt/cluster/consensus/raft/log.py``; snapshot restore + round
    trips can legitimately carry a bytes-json payload, and the
    service's own seed path decodes.  Pre-A7 the shed / ring_set
    replays passed the raw bytes straight to the state machines'
    ``apply`` method, which silently early-returns on non-dict
    (RingRegistry / RingConfig) or raises TypeError
    (MembershipStateMachine's ``list(cmd)``).  Either silent
    misapply or a hard abort on a well-formed on-disk entry --
    exactly what the commit-bound guard was supposed to prevent
    going the OTHER way.

    Returns the decoded dict on success, or None if the bytes blob
    doesn't decode cleanly (caller should ``continue``).
    """
    if isinstance(cmd, (bytes, bytearray, memoryview)):
        try:
            import json  # pylint: disable=import-outside-toplevel

            return json.loads(bytes(cmd).decode("utf-8"))
        except (ValueError, UnicodeDecodeError) as exc:
            log.debug(
                "migration: could not decode bytes log entry cmd (%r): %s",
                bytes(cmd)[:64],
                exc,
            )
            return None
    if isinstance(cmd, str):
        # ``SaltStorage._decode_entry`` round-trips LogEntry.cmd
        # through ``info()`` which UTF-8 decodes bytes to str before
        # caching, so the loaded entry sees ``cmd: str`` for every
        # bytes-shaped on-disk payload.  Decode the JSON here too.
        try:
            import json  # pylint: disable=import-outside-toplevel

            return json.loads(cmd)
        except (ValueError, UnicodeDecodeError) as exc:
            log.debug(
                "migration: could not decode str log entry cmd (%r): %s",
                cmd[:64],
                exc,
            )
            return None
    return cmd


def perform_shed(
    opts,
    ring,
    banks=("jobs/loads", "jobs/minions", "jobs/endtimes", "jobs/nocache"),
    subbank_template="jobs/returns/{key}",
    driver=None,
    dry_run=False,
):
    """
    Drop the cache entries this master no longer owns under *ring*.

    Mirrors the operator-runner contract of
    ``salt.runners.cluster.shed_unowned`` but takes *opts* as an
    explicit argument so the publish daemon can call it without the
    loader's ``__opts__`` injection.

    Returns the same structured dict :func:`shed_unowned` returns
    (status / dropped / kept / subbanks_dropped / dry_run / ring).
    A "skipped" status carries a ``reason`` field; an "ok" status
    means the walk completed.
    """
    # Lazy imports — this module is loaded by the runner subprocess
    # which doesn't always have consensus deps available.
    import salt.cache  # pylint: disable=import-outside-toplevel
    from salt.cluster.consensus.raft.log import (  # pylint: disable=import-outside-toplevel
        RING_STATUS_ACTIVE,
        Log,
        LogEntryType,
        MembershipStateMachine,
        RingConfigStateMachine,
        RingRegistryStateMachine,
    )
    from salt.cluster.consensus.storage import (  # pylint: disable=import-outside-toplevel
        SaltStorage,
    )
    from salt.cluster.ring import HashRing  # pylint: disable=import-outside-toplevel

    if not ring:
        raise ValueError("perform_shed requires a non-empty 'ring'")
    if not banks:
        raise ValueError("perform_shed requires at least one bank")

    node_id = (opts.get("id") and _cluster_node_id(opts)) or "unknown"

    # Cluster registry replay — same shape the runner uses.
    #
    # Bound the replay by the persisted ``commit_index`` so an
    # uncommitted log entry (one the leader appended but never
    # committed; e.g., a crash after fsync-log-append but before the
    # commit broadcast) does NOT feed the shed state machine.  Applying
    # an uncommitted entry here could pin the SM above the Raft commit
    # index and then shed from an unauthoritative view -- in the worst
    # case dropping legitimately-committed keys on this master.  Mirror
    # of the guard in
    # :meth:`salt.cluster.consensus.service.RaftService._seed_membership_from_log`.
    # Older state files read ``commit_index == -1`` from ``load_state``;
    # in that case fall back to the historical "apply everything"
    # behaviour (safe because a cluster that was previously up had its
    # entries committed before they reached disk via AppendEntries).
    cluster_storage = SaltStorage(node_id, opts, ring_id="cluster")
    cluster_state = cluster_storage.load_state()
    cluster_commit_bound = cluster_state.get("commit_index", -1)
    registry_sm = RingRegistryStateMachine()
    Log(
        storage=cluster_storage,
        state_machines={"ring_registry_sm": registry_sm},
    )
    for entry in cluster_storage.load_log():
        if cluster_commit_bound >= 0 and entry.index > cluster_commit_bound:
            continue
        cmd = _decode_log_cmd(entry.cmd)
        if cmd is None:
            continue
        if entry.type == LogEntryType.RING_REGISTRY:
            registry_sm.apply(cmd, index=entry.index)
    registry_entry = registry_sm.get(ring)
    if not registry_entry or registry_entry.get("status") != RING_STATUS_ACTIVE:
        return {
            "status": "skipped",
            "reason": f"ring {ring!r} is not active in the registry",
            "ring": ring,
            "dropped": 0,
            "kept": 0,
            "subbanks_dropped": 0,
            "dry_run": dry_run,
        }
    if node_id not in registry_entry.get("founding_voters", []):
        return {
            "status": "skipped",
            "reason": (
                f"this master ({node_id}) is not a founding voter of ring {ring!r}"
            ),
            "ring": ring,
            "dropped": 0,
            "kept": 0,
            "subbanks_dropped": 0,
            "dry_run": dry_run,
        }

    # Per-ring membership + ring-policy replay.  ``RingConfigStateMachine``
    # carries the committed ``replicas`` factor; without replaying it we
    # would build a ``HashRing(replicas=1)`` here and treat every N>1
    # replica slot as unowned -- which would evict legitimate secondary
    # copies of every key.  Replicas default to 1 for rings whose log has
    # no RING_CONFIG entry (never set via ``cluster.ring_set``), which
    # preserves pre-N-way behaviour.
    # Same commit-bound guard as the cluster-registry replay above:
    # applying an uncommitted RING_CONFIG here would build a
    # ``HashRing(replicas=<stale>)`` and either keep too many keys
    # (replicas too high) or evict legitimate replicas (replicas too
    # low).  Applying an uncommitted CONFIG would build an
    # incorrect voter set and shed from a view the cluster never
    # agreed on.
    ring_storage = SaltStorage(node_id, opts, ring_id=ring)
    ring_state = ring_storage.load_state()
    ring_commit_bound = ring_state.get("commit_index", -1)
    ring_membership_sm = MembershipStateMachine()
    ring_config_sm = RingConfigStateMachine()
    Log(
        storage=ring_storage,
        state_machines={
            "membership_sm": ring_membership_sm,
            "ring_sm": ring_config_sm,
        },
    )
    for entry in ring_storage.load_log():
        if ring_commit_bound >= 0 and entry.index > ring_commit_bound:
            continue
        cmd = _decode_log_cmd(entry.cmd)
        if cmd is None:
            continue
        if entry.type == LogEntryType.CONFIG:
            ring_membership_sm.apply(cmd, index=entry.index)
        elif entry.type == LogEntryType.RING_CONFIG:
            ring_config_sm.apply(cmd, index=entry.index)
    voters = ring_membership_sm.current_voters() or registry_entry.get(
        "founding_voters", []
    )
    if not voters:
        return {
            "status": "skipped",
            "reason": f"ring {ring!r} has no committed voters yet",
            "ring": ring,
            "dropped": 0,
            "kept": 0,
            "subbanks_dropped": 0,
            "dry_run": dry_run,
        }

    hash_ring = HashRing(replicas=ring_config_sm.replicas)
    hash_ring.rebuild(voters)

    if driver is None:
        driver = opts.get("cache") or opts.get("keys.cache_driver")
    cache = salt.cache.Cache(opts, driver=driver)

    primary_bank = banks[0]
    unowned_primary_keys = []
    dropped, kept = 0, 0
    for idx, bank in enumerate(banks):
        try:
            keys = list(cache.list(bank))
        except Exception:  # pylint: disable=broad-except
            continue
        for key in keys:
            # Any-replica semantics: keep iff this master is in the
            # replica set.  Primary + N-1 successors all treat the
            # key as owned so an outage-driven write to a secondary
            # replica is NOT dropped on a subsequent shed pass.
            if hash_ring.owns_any(key, node_id):
                kept += 1
                continue
            if idx == 0:
                unowned_primary_keys.append(key)
            if not dry_run:
                try:
                    # Shed-flushes are LOCAL-only: this master lost
                    # its replica slot and its on-disk copy is now
                    # stale.  Replicating the flush would erase the
                    # key from the legitimate replicas that still own
                    # it, so pass ``_already_replicated=True`` to the
                    # facade to suppress fan-out.  Independent of the
                    # ``cluster_cache_flush_replication`` opt -- shed
                    # NEVER replicates its flush regardless of config.
                    cache.flush(bank, key, _already_replicated=True)
                except Exception:  # pylint: disable=broad-except
                    continue
            dropped += 1

    subbanks_dropped = 0
    if subbank_template and unowned_primary_keys:
        for key in unowned_primary_keys:
            subbank = subbank_template.format(key=key)
            if not dry_run:
                try:
                    # Same no-replicate rationale as the primary-bank
                    # flush above.
                    cache.flush(subbank, _already_replicated=True)
                except Exception:  # pylint: disable=broad-except
                    continue
            subbanks_dropped += 1

    log.info(
        "perform_shed: ring=%s dropped=%d kept=%d subbanks_dropped=%d "
        "dry_run=%s (primary_bank=%s)",
        ring,
        dropped,
        kept,
        subbanks_dropped,
        dry_run,
        primary_bank,
    )
    return {
        "status": "ok",
        "ring": ring,
        "dropped": dropped,
        "kept": kept,
        "subbanks_dropped": subbanks_dropped,
        "dry_run": dry_run,
    }


def write_shed_status(opts, result, source):
    """
    Persist a shed result for ``cluster.shed_status`` to surface.

    *source* explains who triggered the shed:

    * ``"runner"`` — this master ran ``cluster.shed_unowned``
      directly.
    * ``"runner_originator"`` — this master is the originator of a
      ``cluster.shed_unowned_all`` fan-out and ran its local pass.
    * ``"peer_request"`` — a peer's ``shed-request`` event reached
      this master.

    The sentinel is rewritten on every shed run.  Operators
    inspecting it always see the most-recent result.

    Writes are atomic — tmp file + rename — so a concurrent reader
    or a second writer mid-write never sees a partial JSON document.
    The bug this fixes: ``shed_unowned_all`` fan-out occasionally
    arrives twice at the same peer (see the ``self.pushers``
    duplication note in MULTI_RING_DESIGN.md), and the second write
    used to overwrite mid-stream and produce invalid JSON.
    """
    import json  # pylint: disable=import-outside-toplevel

    import salt.utils.atomicfile  # pylint: disable=import-outside-toplevel

    cachedir = opts.get("cachedir")
    if not cachedir:
        return
    path = os.path.join(cachedir, SHED_STATUS_FILENAME)
    body = dict(result)
    body["source"] = source
    body["updated_at"] = time.time()
    try:
        with salt.utils.atomicfile.atomic_open(path, "w") as fp:
            json.dump(body, fp)
    except OSError as exc:
        log.warning("shed-status: failed to write sentinel %s: %s", path, exc)
