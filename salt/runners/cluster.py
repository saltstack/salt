"""
Salt runner for cluster ring management and inspection.

Query-only operator surface for the Raft-backed cluster.  Reads come
from the per-master persisted Raft state on disk, so the runner does
not need IPC into the publish daemon's ``RaftService`` (which is a
separate process and not reachable from a runner subprocess).

CLI Examples:

.. code-block:: bash

    # Show this master's view of the cluster voter/learner set.
    salt-run cluster.members

    # Show this master's current ring state.
    salt-run cluster.ring_info

.. versionadded:: 3009.0
"""

import logging

log = logging.getLogger(__name__)


def members():
    """
    Return this master's view of the cluster's committed Raft membership.

    Reads the persisted Raft log and snapshot from the local
    ``SaltStorage`` and replays committed CONFIG entries through a
    fresh :class:`~salt.cluster.consensus.raft.log.MembershipStateMachine`.
    The returned set is what *this master* has applied locally — in a
    healthy cluster every master converges to the same answer, but the
    response is local-only and may briefly diverge during membership
    changes.

    Output:

    .. code-block:: python

        {
            "node_id":            str,         # this master's interface
            "voters":             [str, ...],  # sorted
            "learners":           [str, ...],  # sorted
            "membership_version": int,         # log index of latest CONFIG entry
            "voter_count":        int,
            "learner_count":      int,
        }

    ``membership_version`` is ``-1`` when no CONFIG entry has been
    applied yet (e.g. a fresh master that has not finished joining).

    CLI Example:

    .. code-block:: bash

        salt-run cluster.members

    .. versionadded:: 3009.0
    """
    # Lazy imports — the consensus modules are optional when Salt is
    # installed without cluster support.
    import salt.cluster  # pylint: disable=import-outside-toplevel
    from salt.cluster.consensus.raft.log import (  # pylint: disable=import-outside-toplevel
        Log,
        LogEntryType,
        MembershipStateMachine,
    )
    from salt.cluster.consensus.storage import (  # pylint: disable=import-outside-toplevel
        SaltStorage,
    )

    # [NF1] Route node_id through salt.cluster.node_id() so the
    # SaltStorage path matches the daemon's.  ``apply_master_config``
    # appends ``_master`` when ``id:`` is not configured; the daemon
    # strips it before keying storage.  Raw ``__opts__["id"]`` would
    # read a different (empty) path.  See also [A1] in ring_set.
    node_id = salt.cluster.node_id(__opts__)

    membership_sm = MembershipStateMachine()
    storage = SaltStorage(node_id, __opts__)
    # ``Log.__init__`` loads any persisted snapshot and restores the
    # registered state machines from it.  We then replay any post-
    # snapshot CONFIG entries below.
    log_ = Log(
        storage=storage,
        state_machines={"membership_sm": membership_sm},
    )

    # Replay CONFIG entries that landed after the snapshot.  Storage
    # holds entries in log order; non-CONFIG entries (COMMAND, RING_CONFIG)
    # are skipped because they don't move membership.
    for entry in log_.entries:
        if entry.type == LogEntryType.CONFIG:
            membership_sm.apply(entry.cmd, index=entry.index)

    voters = membership_sm.current_voters()
    learners = membership_sm.current_learners()

    # Term and most-recently-observed leader come from ``save_state``.
    # See ``salt/cluster/consensus/storage.py`` for the on-disk shape.
    # ``leader_id`` is observability only — Raft itself derives the
    # leader from incoming AppendEntries.  Persisted here so a
    # read-only consumer answers "who's the leader" without IPC; may
    # be stale on a partitioned follower that hasn't heard from the
    # current term's leader.
    raw_state = storage.load_state()
    term = raw_state.get("term", 0)
    leader_id = raw_state.get("leader_id")

    # Voter-health surface, if the leader's watchdog has written its
    # sentinel.  Absence of the file means either auto-replacement was
    # never armed on this node or the watchdog has not run yet — either
    # way, an empty list is the honest answer.
    health = _read_health_sentinel()
    return {
        "node_id": node_id,
        "voters": voters,
        "learners": learners,
        "membership_version": membership_sm.membership_version,
        "voter_count": len(voters),
        "learner_count": len(learners),
        "leader_id": leader_id,
        "term": term,
        "unhealthy_voters": health.get("unhealthy_voters", []),
        "recently_demoted": health.get("recently_demoted", []),
    }


def rings():
    """
    Return the cluster-log multi-ring registry as this master sees it.

    Reads the persisted cluster Raft log on this master and replays
    every committed ``RING_REGISTRY`` entry through a fresh
    :class:`~salt.cluster.consensus.raft.log.RingRegistryStateMachine`.
    The result is the registry view *this* master has applied
    locally — in a healthy cluster every master converges to the
    same answer, but during a membership change a follower may lag
    by a heartbeat.

    For each active ring the per-ring Raft log is also replayed to
    surface the committed ``replicas`` factor; this mirrors what
    ``cluster.shed_unowned`` reads to build its ``HashRing``.  Rings
    with no committed ``RING_CONFIG`` report ``replicas=1``
    (pre-N-way default).

    Output:

    .. code-block:: python

        {
            "node_id": str,                # this master's interface
            "rings": {
                "<ring_id>": {
                    "founding_voters": [str, ...],
                    "status":          "active" | "destroyed",
                    "replicas":        int,  # committed replica factor
                    # [R3.2] last leader observed by this master for the
                    # ring; ``None`` if no leader has been seen yet (or
                    # if the per-ring state file is missing).  Operators
                    # directed here by ``cluster.ring_set`` preflight
                    # errors use this to find the master to retry on.
                    "leader_id":       str | None,
                },
                ...
            },
            "active_rings":       [str, ...],   # sorted, status=="active" only
            "registry_version":   int,          # log index of last commit, -1 if none
        }

    CLI Example:

    .. code-block:: bash

        salt-run cluster.rings

    .. versionadded:: 3009.0
    """
    import salt.cluster  # pylint: disable=import-outside-toplevel
    from salt.cluster.consensus.raft.log import (  # pylint: disable=import-outside-toplevel
        Log,
        LogEntryType,
        RingConfigStateMachine,
        RingRegistryStateMachine,
    )
    from salt.cluster.consensus.storage import (  # pylint: disable=import-outside-toplevel
        SaltStorage,
    )

    if __opts__.get("id"):
        node_id = salt.cluster.node_id(__opts__)
    else:
        node_id = __opts__.get("interface") or "unknown"
    registry_sm = RingRegistryStateMachine()
    storage = SaltStorage(node_id, __opts__)
    log_ = Log(
        storage=storage,
        state_machines={"ring_registry_sm": registry_sm},
    )
    for entry in log_.entries:
        if entry.type == LogEntryType.RING_REGISTRY:
            registry_sm.apply(entry.cmd, index=entry.index)

    # [A2] For every known ring, replay the ring's own Raft log and
    # extract the committed ``replicas`` from RingConfigStateMachine.
    # Bounded by the ring's persisted ``commit_index`` -- mirrors the
    # same shape as ``migration.perform_shed`` so an uncommitted
    # RING_CONFIG does not leak a mis-advertised replicas value.
    enriched = {}
    for ring_id, entry in registry_sm.rings().items():
        ring_replicas = 1
        # [R3.2] default to None so a missing / corrupted per-ring
        # state file does not break the overall answer shape -- the
        # error message that directs operators here promises a
        # ``leader_id`` field and must still ship one.
        ring_leader_id = None
        try:
            ring_storage = SaltStorage(node_id, __opts__, ring_id=ring_id)
            ring_state = ring_storage.load_state()
            ring_commit_bound = ring_state.get("commit_index", -1)
            # [R3.2] ``load_state`` is already read above for the
            # commit_index bound; surface its ``leader_id`` directly.
            # The preflight at ``_assert_ring_hosted_locally_or_raise``
            # reads from the same on-disk shape, so the two surfaces
            # agree.
            ring_leader_id = ring_state.get("leader_id")
            ring_config_sm = RingConfigStateMachine()
            for ring_entry in ring_storage.load_log():
                if ring_commit_bound >= 0 and ring_entry.index > ring_commit_bound:
                    continue
                cmd = ring_entry.cmd
                if isinstance(cmd, (bytes, bytearray, memoryview, str)):
                    import json  # pylint: disable=import-outside-toplevel

                    raw = (
                        bytes(cmd).decode("utf-8")
                        if isinstance(cmd, (bytes, bytearray, memoryview))
                        else cmd
                    )
                    try:
                        cmd = json.loads(raw)
                    except (ValueError, UnicodeDecodeError):
                        continue
                if ring_entry.type == LogEntryType.RING_CONFIG:
                    ring_config_sm.apply(cmd, index=ring_entry.index)
            ring_replicas = int(ring_config_sm.replicas)
        except Exception as exc:  # pylint: disable=broad-except
            # Per-ring failure must not nuke the full rings() answer.
            log.warning(
                "cluster.rings: could not replay ring %r replicas: %s",
                ring_id,
                exc,
            )
        new_entry = dict(entry)
        new_entry["replicas"] = ring_replicas
        new_entry["leader_id"] = ring_leader_id
        enriched[ring_id] = new_entry

    return {
        "node_id": node_id,
        "rings": enriched,
        "active_rings": registry_sm.active_rings(),
        "registry_version": registry_sm.registry_version,
    }


def routes():
    """
    Return the cluster-log data-type -> ring routing table as this
    master sees it.

    Reads the persisted cluster Raft log and replays every committed
    ``ROUTE`` entry through a fresh
    :class:`~salt.cluster.consensus.raft.log.RoutingStateMachine`.
    Same caveats as :func:`rings`: a follower's view may briefly
    lag the leader during a routing change.

    Output:

    .. code-block:: python

        {
            "node_id":         str,
            "routes":          {"<data_type>": "<ring_id>" | None, ...},
            "routing_version": int,           # log index of last commit, -1
            "drop_stats":      {              # see ring_membership.drop_stats
                "<data_type>": {
                    "ring_id":           str,
                    "not_a_member":      int,
                    "other_ring_member": int,
                },
                ...
            },
        }

    The ``drop_stats`` field is local-process only — it reflects what
    *this* master has gated since startup.  ``not_a_member`` is the
    misconfig signal: a non-zero count means traffic for the named
    data type landed on a master that isn't in the routed ring (the
    load balancer probably needs adjusting).

    Note: the runner subprocess and the publish daemon are separate
    processes with their own counter state, so this surface reflects
    the runner's view, not the daemon's.  For an operational signal
    use ``grep "ring_membership: dropping"`` in the master log.

    CLI Example:

    .. code-block:: bash

        salt-run cluster.routes

    .. versionadded:: 3009.0
    """
    import salt.cluster  # pylint: disable=import-outside-toplevel
    from salt.cluster import ring_membership  # pylint: disable=import-outside-toplevel
    from salt.cluster.consensus.raft.log import (  # pylint: disable=import-outside-toplevel
        Log,
        LogEntryType,
        RoutingStateMachine,
    )
    from salt.cluster.consensus.storage import (  # pylint: disable=import-outside-toplevel
        SaltStorage,
    )

    # [NF1] Strip ``_master`` suffix via salt.cluster.node_id so the
    # runner reads the same SaltStorage path the daemon writes to.
    # See also [A1] in ring_set.
    node_id = salt.cluster.node_id(__opts__)
    routing_sm = RoutingStateMachine()
    storage = SaltStorage(node_id, __opts__)
    log_ = Log(
        storage=storage,
        state_machines={"routing_sm": routing_sm},
    )
    for entry in log_.entries:
        if entry.type == LogEntryType.ROUTE:
            routing_sm.apply(entry.cmd, index=entry.index)

    return {
        "node_id": node_id,
        "routes": routing_sm.routes(),
        "routing_version": routing_sm.routing_version,
        "drop_stats": ring_membership.drop_stats(),
    }


def _read_health_sentinel():
    """
    Read the per-master health sentinel written by
    ``RaftService._check_voter_health``.

    Returns an empty dict if the sentinel is missing or unreadable.
    The sentinel is leader-written today (so only the current leader's
    cachedir holds a fresh copy); a non-leader's reply has empty lists
    even when the cluster has unhealthy voters.  Operators should
    invoke this runner against a known voter to get accurate signal.
    """
    import json  # pylint: disable=import-outside-toplevel
    import os  # pylint: disable=import-outside-toplevel

    import salt.utils.files  # pylint: disable=import-outside-toplevel

    cachedir = __opts__.get("cachedir")
    if not cachedir:
        return {}
    path = os.path.join(cachedir, "cluster-health.json")
    try:
        with salt.utils.files.fopen(path) as fp:
            return json.load(fp)
    except (OSError, ValueError):
        return {}


def sync_roots(roots="both"):
    """
    Push this master's ``file_roots`` and/or ``pillar_roots`` to every
    other cluster master.

    Runs the operator-driven counterpart of the bulk state-sync that
    fires automatically during a cluster join.  Use it when the
    canonical content on this master has changed and you want every
    peer to pick up the new files without restarting them or waiting
    for the next join handshake.

    The runner fires a local event; the master daemon picks it up and
    fans out chunks to every peer over the encrypted cluster pub bus
    (same transport as the join-time state-sync).  Returns immediately
    after the event is fired — the actual sync runs asynchronously in
    the master process.  Check each peer's master log for the
    ``state-sync ... installed N items`` lines to confirm delivery.

    :param roots: ``"file"``, ``"pillar"``, or ``"both"`` (default
                  ``"both"``).  Selects which content trees to sync.

    CLI Example:

    .. code-block:: bash

        # Push both file_roots and pillar_roots to all peers
        salt-run cluster.sync_roots

        # Push only file_roots
        salt-run cluster.sync_roots roots=file

    .. versionadded:: 3009.0
    """
    if roots not in ("file", "pillar", "both"):
        raise ValueError(f"roots must be 'file', 'pillar', or 'both', got {roots!r}")
    # Lazy imports — keep the runner module light.
    import salt.utils.event  # pylint: disable=import-outside-toplevel

    cluster_id = __opts__.get("cluster_id")
    if not cluster_id:
        return {
            "status": "skipped",
            "reason": "no cluster_id configured; this master is not a cluster member",
        }

    channels = []
    if roots in ("file", "both"):
        channels.append("file_roots")
    if roots in ("pillar", "both"):
        channels.append("pillar_roots")

    with salt.utils.event.get_event(
        "master",
        sock_dir=__opts__["sock_dir"],
        opts=__opts__,
        listen=False,
    ) as event:
        event.fire_event(
            {"channels": channels},
            "cluster/runner/sync_roots",
        )
    return {
        "status": "fan-out initiated",
        "channels": channels,
        "cluster_id": cluster_id,
        "note": (
            "The sync runs asynchronously inside the master daemon.  Tail "
            "each peer's master log for the 'state-sync ... installed N items' "
            "lines to confirm delivery."
        ),
        # Reviewer correction Q4: the publish daemon's sender-side gate
        # skips un-joined peers with a WARN (``cluster.sync_roots: skipping
        # un-joined peers [...]; roots will be caught up via state-sync on
        # their next handshake``).  Un-joined peers receive the push once
        # they complete the cluster handshake via the join-time
        # state-sync catch-up (not via the pending-queue replay, because
        # sync_roots is a multi-event session).  Operators seeing an
        # incomplete push should wait for every peer to join and re-run.
        "skipped_peers_note": (
            "Un-joined peers are enumerated on each master's log with the "
            "'cluster.sync_roots: skipping un-joined peers' prefix.  "
            "Catch-up happens automatically on their next handshake."
        ),
    }


def ring_info():
    """
    Return a snapshot of this master's ring state.

    Reads the per-process ring populated by
    :class:`~salt.cluster.consensus.service.RaftService`.  Output:

    .. code-block:: python

        {
            "is_clustered": bool,
            "node_count":   int,
            "nodes":        [str, ...],   # sorted
            "vnodes":       int,
        }

    Note that runners run in their own subprocess; the ring instance
    they see is **not** the publish daemon's ring.  In the current
    design that subprocess never has a populated ring, so this
    function will always report ``is_clustered=False`` until stage 2
    introduces a process-shared ring (see ``GAPS.md``).  The signature
    is stable so the caller's contract does not change when the
    backing source does.

    For the committed ``replicas`` factor per ring, use
    :func:`rings` -- it replays the per-ring Raft log and reports the
    authoritative configuration (``ring_info`` cannot, because its
    source is the empty subprocess ring).

    CLI Example:

    .. code-block:: bash

        salt-run cluster.ring_info
    """
    # Lazy import — the cluster module is optional when Salt is
    # installed without consensus support.
    from salt.cluster import ring_membership  # pylint: disable=import-outside-toplevel

    ring = ring_membership.get_ring()
    # [A2] ``replicas`` deliberately NOT exposed here.  The runner
    # subprocess's ring is empty (never receives RING_CONFIG applies
    # from the daemon); any value we surface would always be 1
    # regardless of what ``cluster.ring_set replicas=N`` committed.
    # Operators who need the committed factor call ``cluster.rings``
    # (per-ring replay from the local Raft log).
    return {
        "is_clustered": bool(ring.is_clustered),
        "node_count": ring.node_count(),
        "nodes": sorted(ring.nodes()),
        "vnodes": ring.token_count() // max(1, ring.node_count() or 1),
    }


def _fire_cluster_event(tag, data):
    """
    Shared helper: fire *tag* with *data* on the master's local event
    bus.  The publish daemon's ``publish_payload`` intercepts the
    event and dispatches to ``RaftService``.

    Returns the fire-and-forget result; the runner subprocess is
    done as soon as the event is on the bus.  Operators check
    ``cluster.members`` or other read-only runners to confirm the
    proposed entry committed.
    """
    import salt.utils.event  # pylint: disable=import-outside-toplevel

    cluster_id = __opts__.get("cluster_id")
    if not cluster_id:
        return {
            "status": "skipped",
            "reason": "no cluster_id configured; this master is not a cluster member",
        }
    with salt.utils.event.get_event(
        "master",
        sock_dir=__opts__["sock_dir"],
        opts=__opts__,
        listen=False,
    ) as event:
        event.fire_event(data, tag)
    return {
        "status": "fan-out initiated",
        "tag": tag,
        "data": data,
        # Reviewer correction Q4: the publish daemon's gate skips
        # un-joined peers on multi-ring / sync_roots / collect fan-outs
        # and emits a WARN naming them.  Multi-ring runners rely on
        # Raft log replication to carry the committed entry to any
        # peer that was skipped, so the fan-out gate is defence in
        # depth -- the propose still happens on the leader, and
        # AppendEntries delivers the commit.  Operators seeing
        # ``multi-ring fan-out: skipping un-joined peers`` can wait
        # for the peer to join and re-run to force an eager push.
        "skipped_peers_note": (
            "Un-joined peers are enumerated on each master's log with "
            "the 'multi-ring fan-out: skipping un-joined peers' prefix.  "
            "Raft AppendEntries delivers the committed entry once the "
            "peer completes its handshake."
        ),
    }


def ring_create(name, voters):
    """
    Create a named ring with the given founding voters.

    Fires a ``cluster/runner/ring_create`` event on the master's
    local bus; the publish daemon intercepts it and proposes a
    ``RING_REGISTRY`` entry through the cluster Raft group.  Each
    master that is in *voters* will then bring up the per-ring
    Raft group locally when the registry entry commits.

    :param name:   Operator-chosen ring identifier (e.g. ``"jobs"``).
    :param voters: List of master node-ids (interface addresses) to
                   serve as the founding voter set of the ring.

    Asymmetric with ``cluster.ring_destroy``: this runner only
    requests creation — bring-up of the per-ring Node is driven by
    the registry's commit callback inside the daemon.

    CLI Example:

    .. code-block:: bash

        salt-run cluster.ring_create name=jobs voters='["m1","m2","m3"]'
    """
    if not name:
        raise ValueError("cluster.ring_create requires a non-empty 'name'")
    if not voters:
        raise ValueError("cluster.ring_create requires a non-empty 'voters' list")
    return _fire_cluster_event(
        "cluster/runner/ring_create",
        {"ring_id": name, "founding_voters": list(voters)},
    )


def ring_destroy(name):
    """
    Mark the named ring as destroyed.

    Fires a ``cluster/runner/ring_destroy`` event; the publish daemon
    proposes a ``RING_REGISTRY`` entry with ``status="destroyed"``.
    Once committed, every master that hosted the ring's Raft group
    tears it down locally.  The on-disk state is left in place so an
    operator who re-creates the same ring picks up the persisted
    state.

    :param name: Ring identifier (must match the ``name`` used at
                 :func:`ring_create` time).

    CLI Example:

    .. code-block:: bash

        salt-run cluster.ring_destroy name=jobs
    """
    if not name:
        raise ValueError("cluster.ring_destroy requires a non-empty 'name'")
    return _fire_cluster_event(
        "cluster/runner/ring_destroy",
        {"ring_id": name},
    )


def route_set(data_type, ring):
    """
    Route a data type to a named ring.

    Fires a ``cluster/runner/route_set`` event; the publish daemon
    proposes a ``ROUTE`` entry through the cluster Raft group.  Once
    committed, gate sites in :mod:`salt.master` consult the routing
    table when they receive a write for *data_type* and defer to
    that ring's :meth:`HashRing.owns` answer.

    :param data_type: Logical cache identifier (e.g. ``"jobs"``).
    :param ring:      Ring name to route to (must have been created
                      via :func:`ring_create`).

    CLI Example:

    .. code-block:: bash

        salt-run cluster.route_set data_type=jobs ring=jobs
    """
    if not data_type:
        raise ValueError("cluster.route_set requires a non-empty 'data_type'")
    if not ring:
        raise ValueError("cluster.route_set requires a non-empty 'ring'")
    # [P1.3] Operator safety gate: the cache side of ring routing is
    # N-way but the resource-registry side is still 1-of-N.  Routing
    # ``resource_grains`` to ``ring`` would make the grain cache
    # N-way while the backing registry stays 1-of-N -- a dispatcher
    # that resolves an SRN from a grain match on master-B would then
    # find a registry MISS on master-B (the SRN lives only on the
    # primary).  Refuse the configuration; the follow-up PR shipping
    # resource-registry N-way lifts this gate.
    if data_type == "resource_grains":
        raise ValueError(
            "cluster.route_set: refusing to route 'resource_grains' to a ring. "
            "The resource-registry side is still 1-of-N while the cache is "
            "N-way; this split produces grain-match vs registry-lookup "
            "divergence on non-primary replicas.  Track the follow-up in "
            "agents/reports/ring-n-way-adv-design.md Finding 4."
        )
    return _fire_cluster_event(
        "cluster/runner/route_set",
        {"data_type": data_type, "ring_id": ring},
    )


def route_clear(data_type):
    """
    Clear the route for a data type, returning it to broadcast.

    Fires a ``cluster/runner/route_clear`` event; the publish daemon
    proposes a ``ROUTE`` entry mapping *data_type* to ``None``.
    Once committed, every master mirrors the data type's writes
    again (the pre-multi-ring default).

    :param data_type: Logical cache identifier (e.g. ``"jobs"``).

    CLI Example:

    .. code-block:: bash

        salt-run cluster.route_clear data_type=jobs
    """
    if not data_type:
        raise ValueError("cluster.route_clear requires a non-empty 'data_type'")
    return _fire_cluster_event(
        "cluster/runner/route_clear",
        {"data_type": data_type},
    )


_DEFAULT_SHED_BANKS = (
    "jobs/loads",
    "jobs/minions",
    "jobs/endtimes",
    "jobs/nocache",
)
_DEFAULT_SUBBANK_TEMPLATE = "jobs/returns/{key}"


def shed_unowned(
    ring,
    banks=_DEFAULT_SHED_BANKS,
    subbank_template=_DEFAULT_SUBBANK_TEMPLATE,
    driver=None,
    dry_run=False,
):
    """
    Drop cache entries this master does not own for the named ring.

    The migration "going in" runner.  After
    ``cluster.ring_create``/``route_set`` have wired *ring* into the
    routing table and the per-ring Raft group has elected a leader,
    every master still has the *full* keyspace in its caches (a
    legacy of the pre-multi-ring broadcast era).  This runner walks
    the configured cache banks on this master and deletes the entries
    that hash to other ring members.

    :param ring:             Ring identifier whose voter set defines
                             ownership.
    :param banks:            Cache banks to scan.  Defaults match the
                             :mod:`salt.returners.salt_cache` job
                             layout (``jobs/loads`` is the primary
                             JID index; the others are sibling banks
                             keyed by JID).  Operators routing other
                             caches override.
    :param subbank_template: Optional ``str.format``-able template.
                             When set, for each unowned key found in
                             the first ``banks`` entry the runner
                             also flushes the templated bank in its
                             entirety — used for the salt_cache
                             returner's per-JID returns bank
                             (``"jobs/returns/{key}"``).  Pass
                             ``None`` for caches without sub-banks.
    :param driver:           Optional override for the
                             ``salt.cache.Cache`` driver.  Defaults
                             to the ``cache:`` opt — the same driver
                             the returner writes through.
    :param dry_run:          If ``True``, compute the counts but
                             don't flush anything.  Use to preview
                             the partition before committing.

    Returns a structured result::

        {
            "status":           "ok" | "skipped",
            "ring":             str,
            "dropped":          int,   # primary-bank entries flushed
            "kept":             int,   # primary-bank entries this master owns
            "subbanks_dropped": int,   # cascade banks flushed wholesale
            "dry_run":          bool,
        }

    Reads membership from local persisted Raft state (same path
    ``cluster.members`` already uses) so the runner subprocess can
    answer "what does the ring look like?" without IPC into the
    publish daemon.

    CLI Examples:

    .. code-block:: bash

        # Preview which JIDs would be dropped on this master.
        salt-run cluster.shed_unowned ring=jobs dry_run=True

        # Commit the deletions on the default jobs/* banks.
        salt-run cluster.shed_unowned ring=jobs

        # Shard a different cache type (the keys/denied-keys banks
        # are intentionally broadcast and should NOT be sharded; this
        # example assumes the operator has built a routed
        # ``inventory`` cache).
        salt-run cluster.shed_unowned ring=inventory \\
            banks='["inventory/items"]' subbank_template=None
    """
    if not ring:
        raise ValueError("cluster.shed_unowned requires a non-empty 'ring'")
    if not banks:
        raise ValueError("cluster.shed_unowned requires at least one bank")
    # The shed implementation is shared with the daemon-side
    # ``cluster/peer/shed-request`` intercept; both paths call into
    # ``salt.cluster.migration.perform_shed`` so the bank layout +
    # cascade rules stay consistent.
    from salt.cluster import migration  # pylint: disable=import-outside-toplevel

    result = migration.perform_shed(
        __opts__,
        ring,
        banks=banks,
        subbank_template=subbank_template,
        driver=driver,
        dry_run=dry_run,
    )
    migration.write_shed_status(__opts__, result, source="runner")
    return result


_DEFAULT_COLLECT_BANKS = (
    "jobs/loads",
    "jobs/minions",
    "jobs/endtimes",
    "jobs/nocache",
)


def shed_unowned_all(
    ring,
    banks=_DEFAULT_SHED_BANKS,
    subbank_template=_DEFAULT_SUBBANK_TEMPLATE,
    driver=None,
    dry_run=False,
):
    """
    Fan-out :func:`shed_unowned` across every master in the cluster.

    The single-master :func:`shed_unowned` runner drops the local
    master's unowned cache entries.  For a complete migration the
    operator has to run that on every ring member — error-prone
    and verbose for clusters with more than three or four masters.
    This runner solves the operator UX:

    1. Fires a ``cluster/runner/shed_unowned_all`` event from the
       runner subprocess on this master.
    2. The publish daemon intercepts the event, broadcasts a
       ``cluster/peer/shed-request`` event (cluster_aes-encrypted)
       to every peer carrying the runner's parameters.
    3. Each peer's daemon intercepts the request and runs the same
       shed-unowned logic locally, writing a per-master sentinel
       at ``cachedir/cluster-shed-status.json`` so the operator can
       poll for results without tailing logs.
    4. The originator also runs its own local shed inline so the
       runner returns with a useful result even before peer
       sentinels appear.

    :param ring:             Ring identifier whose voter set defines
                             ownership.  Same shape as
                             :func:`shed_unowned`.
    :param banks:            Cache banks to scan; defaults to the
                             salt_cache jobs layout.
    :param subbank_template: Cascade bank template; defaults to
                             ``"jobs/returns/{key}"``.  Pass
                             ``None`` to disable the cascade.
    :param driver:           Optional ``salt.cache.Cache`` driver
                             override.  Defaults to the ``cache:``
                             opt.
    :param dry_run:          When True, runs the partition preview
                             on every master without committing.

    Returns the same shape as :func:`shed_unowned` for *this*
    master's local pass, plus a ``fan_out`` field naming the
    cluster/peer/shed-request event that fanned to peers.
    Per-peer results land in their own sentinel files; operators
    can collect them with ``cluster.shed_status``.

    CLI Example:

    .. code-block:: bash

        # Preview shed across every master in the cluster.
        salt-run cluster.shed_unowned_all ring=jobs dry_run=True

        # Commit shed across every master.
        salt-run cluster.shed_unowned_all ring=jobs
    """
    if not ring:
        raise ValueError("cluster.shed_unowned_all requires a non-empty 'ring'")
    payload = {
        "ring_id": ring,
        "banks": list(banks),
        "subbank_template": subbank_template,
        "driver": driver,
        "dry_run": bool(dry_run),
    }
    # Fire the event so the publish daemon fans it out to peers.
    fan_out = _fire_cluster_event("cluster/runner/shed_unowned_all", payload)
    # Also run locally — operator gets back a meaningful per-master
    # result from this side of the fan-out without polling.
    local = shed_unowned(
        ring,
        banks=banks,
        subbank_template=subbank_template,
        driver=driver,
        dry_run=dry_run,
    )
    return {
        "fan_out": fan_out,
        "local": local,
    }


def shed_status():
    """
    Read this master's local ``cluster-shed-status.json`` sentinel,
    if any.

    The sentinel is written by the master daemon whenever it runs a
    local shed (either operator-triggered ``cluster.shed_unowned``,
    or a peer-triggered fan-out via
    ``cluster.shed_unowned_all``).  Operators check this file
    cluster-wide to confirm shed completed on every master.

    Returns ``{"status": "missing"}`` when no sentinel has been
    written yet — typical on a master that has never run shed.

    CLI Example:

    .. code-block:: bash

        salt-run cluster.shed_status
    """
    import json  # pylint: disable=import-outside-toplevel
    import os  # pylint: disable=import-outside-toplevel

    import salt.utils.files  # pylint: disable=import-outside-toplevel

    cachedir = __opts__.get("cachedir")
    if not cachedir:
        return {"status": "missing", "reason": "no cachedir opt"}
    path = os.path.join(cachedir, "cluster-shed-status.json")
    try:
        with salt.utils.files.fopen(path) as fp:
            return json.load(fp)
    except (OSError, ValueError):
        return {"status": "missing", "path": path}


def collect_from_peers(channels=(), banks=_DEFAULT_COLLECT_BANKS):
    """
    Pull cache contents from every peer to this master.

    The migration "going out" runner — reverses
    :func:`cluster.sync_roots` direction.  This master fires a
    ``cluster/runner/collect_from_peers`` event; the publish daemon
    broadcasts a collect-request to every peer.  Each peer streams
    its cache contents for the requested channels back over the
    existing state-sync chunk transport, and this master's receiver
    applies them locally.

    Use to gather full coverage before flipping
    :func:`cluster.route_clear` a data type back to broadcast: after
    every master has run this runner successfully, every master
    holds the full keyspace again and a route flip won't strand
    reads.

    Two channel families are supported:

    * ``channels`` — fixed state-sync channels ``keys`` and
      ``denied_keys`` (the join-time minion-key transport).
    * ``banks`` — arbitrary :class:`salt.cache.Cache` banks (e.g.
      the salt_cache returner's ``jobs/*`` banks).  Each bank name
      is wrapped as a ``bank:<bank>`` channel on the wire and the
      peer streams it via
      :func:`salt.cluster.state_sync.iter_bank_chunks`.

    :param channels: Iterable of fixed state-sync channel names
                     (subset of ``{"keys", "denied_keys"}``).
                     Defaults to empty; only set when migrating PKI
                     banks (the default keys/denied_keys layout is
                     intentionally broadcast in this branch — see
                     ``MULTI_RING_DESIGN.md``).
    :param banks:    Iterable of :class:`salt.cache.Cache` bank
                     names.  Defaults to the four ``jobs/*`` banks
                     written by :mod:`salt.returners.salt_cache`,
                     which is the production case for multi-ring
                     migrations.

    Fire-and-forget: the runner returns immediately after the event
    is on the bus.  Poll local cache contents (or tail the master
    log for ``state-sync ... installed N items``) to confirm
    delivery from each peer.

    CLI Examples:

    .. code-block:: bash

        # Default: collect the jobs/* banks from every peer.
        salt-run cluster.collect_from_peers

        # Collect a specific bank only.
        salt-run cluster.collect_from_peers banks='["jobs/loads"]'

        # Operator migrating a routed PKI-keys bank (rare).
        salt-run cluster.collect_from_peers channels='["keys"]' banks='[]'
    """
    from salt.cluster.state_sync import (  # pylint: disable=import-outside-toplevel
        BANK_CHANNEL_PREFIX,
    )

    fixed = list(channels) if channels else []
    bank_list = list(banks) if banks else []
    invalid = [ch for ch in fixed if ch not in ("keys", "denied_keys")]
    if invalid:
        raise ValueError(
            f"cluster.collect_from_peers: unsupported fixed channels {invalid!r} "
            "(only 'keys' and 'denied_keys' are recognised; arbitrary cache "
            "banks go through the 'banks' parameter)"
        )
    if not fixed and not bank_list:
        raise ValueError(
            "cluster.collect_from_peers requires at least one channel or bank"
        )
    requested = fixed + [f"{BANK_CHANNEL_PREFIX}{b}" for b in bank_list]
    result = _fire_cluster_event(
        "cluster/runner/collect_from_peers",
        {"channels": requested},
    )
    # Reviewer correction Q4: surface the status-sentinel path and the
    # ``skipped_peers`` operator contract in a backwards-compatible shape.
    # Callers that scripted against ``.get("status") == "fan-out initiated"``
    # keep working; the new keys are informational.  ``skipped_peers`` is
    # populated by the publish daemon when it writes the sentinel JSON
    # (see :meth:`MasterPubServerChannel._init_collect_sentinel` --
    # un-joined peers at request time are enumerated there so operators
    # can distinguish "complete" from "complete-but-partial" without
    # grepping logs).
    import os  # pylint: disable=import-outside-toplevel

    cachedir = __opts__.get("cachedir")
    sentinel_path = (
        os.path.join(cachedir, "cluster-collect-status.json") if cachedir else None
    )
    if isinstance(result, dict):
        result.setdefault("sentinel_path", sentinel_path)
        result.setdefault(
            "skipped_peers_note",
            (
                "Un-joined peers at request time are listed under "
                "'skipped_peers' in the sentinel JSON; the runner is "
                "fire-and-forget so the server-side gate writes the "
                "sentinel before any chunk arrives."
            ),
        )
    return result


def ring_set(name=None, members=None, replicas=None):
    """
    Propose a new policy for the named ring.

    Fires a ``cluster/runner/ring_set`` event; the publish daemon
    proposes a ``RING_CONFIG`` entry on the *ring's own* Raft log
    (not the cluster log).  Partial updates are honoured — omit a
    knob to keep its existing value.

    :param name:     Ring identifier (required).
    :param members:  ``"self"`` (ring is self-only — gate writes
                     broadcast) or ``"voters"`` (ring tracks the
                     ring's committed voter set — gate writes shard).
                     ``None`` keeps the existing value.
    :param replicas: Integer >= 1.  ``None`` keeps the existing value.

    Must be invoked on a master that is a member of the named ring's
    Raft group.  Operators typically discover this by checking
    ``cluster.members`` first to find the ring's current leader.

    CLI Example:

    .. code-block:: bash

        salt-run cluster.ring_set name=jobs members=voters replicas=2
    """
    if not name:
        raise ValueError("cluster.ring_set requires a non-empty 'name'")
    # [P1.4] Pre-flight the ring membership + locally-hosted view so an
    # invocation on a wrong master fails LOUD instead of silently
    # succeeding via the fire-and-forget event path.
    #
    # Pre-fix: ring_set returned a "fan-out initiated" success envelope
    # from _fire_cluster_event unconditionally; the publish-daemon
    # handler then logged a warning and returned when svc._nodes did
    # not host the ring.  Operator thought they bumped replicas but
    # nothing happened.  See adv-operator Finding H2.
    _assert_ring_hosted_locally_or_raise(name)
    payload = {"ring_id": name}
    if members is not None:
        payload["members"] = members
    if replicas is not None:
        payload["replicas"] = int(replicas)
    return _fire_cluster_event("cluster/runner/ring_set", payload)


def _assert_ring_hosted_locally_or_raise(ring_name):
    """
    Raise ValueError if the named ring is not active in the cluster
    registry OR this master is not a founding voter of it.

    Supporting invariant for :func:`ring_set` (and future runners
    that require a ring-member master to issue the call).  Uses the
    same log-replay shape as :func:`rings` / :func:`members` so the
    check runs purely in the runner subprocess with no daemon IPC.

    [A8] Leader-forwarding note: this runner must be invoked on the
    ring's Raft LEADER.  The publish daemon's ``ring_set`` handler
    at ``salt/channel/server.py`` rejects non-leader proposals with
    a WARN and returns (no forward-to-leader plumbing exists in
    ``salt/cluster/consensus/``).  A follower founding voter passes
    this preflight today because the leader state is not persisted
    deterministically on every heartbeat, so a reliable "I'm the
    leader" check cannot be made from the runner subprocess without
    daemon IPC; the softer "I'm a founding voter" check is the best
    gate currently available.  A full fix either implements
    proposer-forwarding in the daemon's ``ring_set`` handler or
    adds a persisted leader lease the runner can consult.  TODO:
    track in a design follow-up.

    This gate still catches the HARD failure mode (``ring_set``
    invoked on a master that isn't a ring member at all), which is
    the dominant operator footgun.
    """
    import salt.cluster  # pylint: disable=import-outside-toplevel
    from salt.cluster.consensus.raft.log import (  # pylint: disable=import-outside-toplevel
        RING_STATUS_ACTIVE,
        Log,
        LogEntryType,
        RingRegistryStateMachine,
    )
    from salt.cluster.consensus.storage import (  # pylint: disable=import-outside-toplevel
        SaltStorage,
    )

    # [A1] Route node_id through salt.cluster.node_id() so the
    # ``_master`` suffix added by ``apply_master_config`` when no
    # explicit ``id`` is configured is stripped before comparing against
    # the ring's founding_voters list.  Pre-fix the raw ``opts["id"]``
    # was e.g. ``"m1_master"`` while voters were ``["m1","m2","m3"]``,
    # so the check raised ValueError for every legitimate call made on
    # a master that did not set ``id:`` explicitly.
    if __opts__.get("id"):
        node_id = salt.cluster.node_id(__opts__)
    else:
        node_id = __opts__.get("interface") or "unknown"
    registry_sm = RingRegistryStateMachine()
    storage = SaltStorage(node_id, __opts__)
    log_ = Log(
        storage=storage,
        state_machines={"ring_registry_sm": registry_sm},
    )
    for entry in log_.entries:
        if entry.type == LogEntryType.RING_REGISTRY:
            # [A7] Mirror RaftService._seed_membership_from_log's
            # bytes-cmd defensive decode AND the str-cmd variant
            # produced by SaltStorage._decode_entry (which UTF-8
            # decodes bytes to str before caching via LogEntry.info).
            cmd = entry.cmd
            if isinstance(cmd, (bytes, bytearray, memoryview, str)):
                import json  # pylint: disable=import-outside-toplevel

                raw = (
                    bytes(cmd).decode("utf-8")
                    if isinstance(cmd, (bytes, bytearray, memoryview))
                    else cmd
                )
                try:
                    cmd = json.loads(raw)
                except (ValueError, UnicodeDecodeError):
                    continue
            registry_sm.apply(cmd, index=entry.index)
    entry = registry_sm.get(ring_name)
    if not entry or entry.get("status") != RING_STATUS_ACTIVE:
        raise ValueError(
            f"cluster.ring_set: ring {ring_name!r} is not active in the "
            f"cluster registry on this master.  Run 'salt-run cluster.rings' "
            f"to see active rings; create the ring with cluster.ring_create "
            f"first."
        )
    voters = entry.get("founding_voters") or []
    if node_id not in voters:
        raise ValueError(
            f"cluster.ring_set: this master ({node_id!r}) is not a founding "
            f"voter of ring {ring_name!r} (voters={voters}).  Run "
            # [A10] the right runner to find the leader is cluster.rings
            # (ring-aware), not cluster.members (cluster voter set).
            f"'salt-run cluster.rings' on a ring member to find the "
            f"current leader, and invoke cluster.ring_set from that master."
        )
    # [A8] Best-effort leader check: the ring's own state file carries
    # the most recently observed leader for the current term.  If the
    # runner subprocess can see it on disk AND it names a different
    # master, reject -- the daemon handler would just log "not leader"
    # and no-op, so failing loud here is operator-friendlier.
    # Leader observation is NOT persisted on every heartbeat, so a
    # stale leader_id can still slip through on a very recently
    # elected leader -- that case still succeeds today (no false
    # negative), and the daemon handler's silent-skip remains the
    # ultimate guard.
    ring_storage = SaltStorage(node_id, __opts__, ring_id=ring_name)
    ring_state = ring_storage.load_state()
    observed_leader = ring_state.get("leader_id")
    if observed_leader and observed_leader != node_id:
        raise ValueError(
            f"cluster.ring_set: this master ({node_id!r}) is a founding "
            f"voter of ring {ring_name!r} but is not its leader "
            f"(last observed leader: {observed_leader!r}).  Followers do "
            f"NOT forward proposals; invoke cluster.ring_set from the "
            f"leader.  Run 'salt-run cluster.rings' to confirm."
        )


# Filename constants matching ``salt.returners.local_cache``.  Kept
# verbatim so the migration is bit-exact against existing on-disk
# state — DO NOT rename without verifying old caches still parse.
_LC_LOAD_P = ".load.p"
_LC_MINIONS_P = ".minions.p"
_LC_SYNDIC_MINIONS_PREFIX = ".minions."  # ".minions.<syndic_id>.p"
_LC_RETURN_P = "return.p"
_LC_OUT_P = "out.p"
_LC_ENDTIME = "endtime"
_LC_NOCACHE = "nocache"


def migrate_jobs_to_cache(dry_run=False):
    """
    Migrate job-cache state from the ``local_cache`` returner layout
    into the bank layout :mod:`salt.returners.salt_cache` uses.

    The default ``master_job_cache: local_cache`` returner writes
    each JID to
    ``<cachedir>/jobs/<2-hex>/<28-hex>/{.load.p, .minions.p,
    <minion_id>/return.p, …}``.  Operators flipping to
    ``master_job_cache: salt_cache`` (the multi-ring-capable
    returner) start with an empty bank set — every job submitted
    before the flip becomes invisible to the new returner.

    This one-shot runner walks the old filesystem layout and
    populates the salt_cache banks::

        <cachedir>/jobs/<2>/<28>/.load.p        -> bank "jobs/loads",     key=jid
        <cachedir>/jobs/<2>/<28>/.minions.p     -> bank "jobs/minions",   key=jid
        <cachedir>/jobs/<2>/<28>/endtime        -> bank "jobs/endtimes",  key=jid
        <cachedir>/jobs/<2>/<28>/nocache        -> bank "jobs/nocache",   key=jid
        <cachedir>/jobs/<2>/<28>/<m>/return.p   -> bank "jobs/returns/<jid>", key=<m>
        <cachedir>/jobs/<2>/<28>/<m>/out.p      -> folded into the same record

    The original files are left in place — operators who want to
    reclaim the disk can ``rm -rf`` ``<cachedir>/jobs`` after
    confirming the new banks are correct (running ``cluster.members``
    /  ``salt-run jobs.list_jobs`` against the new returner is the
    smoke check).

    :param dry_run: If ``True``, walk and count without writing any
                    cache entries.  Use to verify the runner sees
                    every JID before committing.

    Returns a structured result::

        {
            "status":           "ok" | "skipped",
            "scanned":          int,   # JIDs walked
            "migrated":         int,   # JIDs successfully written
            "skipped":          int,   # malformed entries the runner ignored
            "returns_migrated": int,   # minion return records written
            "dry_run":          bool,
            "jobs_root":        str,   # path that was walked
        }

    CLI Examples:

    .. code-block:: bash

        # Preview without writing anything.
        salt-run cluster.migrate_jobs_to_cache dry_run=True

        # Actually copy the state across.
        salt-run cluster.migrate_jobs_to_cache

    Operationally: stop the master before flipping
    ``master_job_cache`` so new writes don't race the migration,
    run this runner, restart the master with the new opt set.
    """
    import os  # pylint: disable=import-outside-toplevel

    import salt.cache  # pylint: disable=import-outside-toplevel
    import salt.payload  # pylint: disable=import-outside-toplevel
    import salt.utils.files  # pylint: disable=import-outside-toplevel

    cachedir = __opts__.get("cachedir")
    if not cachedir:
        return {
            "status": "skipped",
            "reason": "cachedir opt not set; cannot locate jobs root",
            "scanned": 0,
            "migrated": 0,
            "skipped": 0,
            "returns_migrated": 0,
            "dry_run": dry_run,
            "jobs_root": None,
        }
    jobs_root = os.path.join(cachedir, "jobs")
    if not os.path.isdir(jobs_root):
        return {
            "status": "skipped",
            "reason": f"no local_cache jobs root at {jobs_root!r}; nothing to do",
            "scanned": 0,
            "migrated": 0,
            "skipped": 0,
            "returns_migrated": 0,
            "dry_run": dry_run,
            "jobs_root": jobs_root,
        }

    cache = (
        None
        if dry_run
        else salt.cache.Cache(
            __opts__,
            driver=__opts__.get("cache") or __opts__.get("keys.cache_driver"),
        )
    )

    scanned = migrated = skipped = returns_migrated = 0

    for top in sorted(os.listdir(jobs_root)):
        t_path = os.path.join(jobs_root, top)
        if not os.path.isdir(t_path):
            continue
        for jid_hash in sorted(os.listdir(t_path)):
            jid_dir = os.path.join(t_path, jid_hash)
            if not os.path.isdir(jid_dir):
                continue
            scanned += 1
            try:
                ok, ret_count = _migrate_one_jid(
                    jid_dir, cache, dry_run, salt.utils.files, salt.payload
                )
            except Exception:  # pylint: disable=broad-except
                log.exception(
                    "cluster.migrate_jobs_to_cache: failed to migrate %s",
                    jid_dir,
                )
                skipped += 1
                continue
            if ok:
                migrated += 1
                returns_migrated += ret_count
            else:
                skipped += 1

    log.info(
        "cluster.migrate_jobs_to_cache: scanned=%d migrated=%d skipped=%d "
        "returns_migrated=%d dry_run=%s (root=%s)",
        scanned,
        migrated,
        skipped,
        returns_migrated,
        dry_run,
        jobs_root,
    )
    return {
        "status": "ok",
        "scanned": scanned,
        "migrated": migrated,
        "skipped": skipped,
        "returns_migrated": returns_migrated,
        "dry_run": dry_run,
        "jobs_root": jobs_root,
    }


def _migrate_one_jid(jid_dir, cache, dry_run, files_mod, payload_mod):
    """
    Migrate a single ``local_cache`` JID directory.

    Returns ``(success, return_count)``.  *success* is False when the
    JID directory has no usable ``.load.p`` (i.e. a stub left behind
    by an in-flight crash); the caller bumps the ``skipped`` counter
    and moves on.
    """
    import os  # pylint: disable=import-outside-toplevel

    load_path = os.path.join(jid_dir, _LC_LOAD_P)
    if not os.path.isfile(load_path):
        return False, 0
    with files_mod.fopen(load_path, "rb") as fp:
        load = payload_mod.load(fp)
    if not isinstance(load, dict):
        return False, 0
    jid = load.get("jid") or os.path.basename(jid_dir)

    # ``jobs/minions`` — merge the main file with any syndic-supplied
    # variants so the new bank reflects the union (which is also what
    # ``local_cache.get_load`` returns under ``Minions``).
    minions = set()
    for fname in os.listdir(jid_dir):
        if fname == _LC_MINIONS_P or (
            fname.startswith(_LC_SYNDIC_MINIONS_PREFIX) and fname.endswith(".p")
        ):
            try:
                with files_mod.fopen(os.path.join(jid_dir, fname), "rb") as fp:
                    blob = payload_mod.load(fp)
            except Exception:  # pylint: disable=broad-except
                continue
            if isinstance(blob, (list, tuple, set)):
                minions.update(blob)
    minions_list = sorted(minions)

    # ``endtime`` is plain text, not msgpack.
    endtime = None
    endtime_path = os.path.join(jid_dir, _LC_ENDTIME)
    if os.path.isfile(endtime_path):
        try:
            with files_mod.fopen(endtime_path) as fp:
                endtime = float(fp.read().strip())
        except (OSError, ValueError):
            endtime = None

    nocache = os.path.isfile(os.path.join(jid_dir, _LC_NOCACHE))

    # Per-minion returns: each subdir is a minion id.
    returns = {}
    for fname in os.listdir(jid_dir):
        sub = os.path.join(jid_dir, fname)
        if not os.path.isdir(sub):
            continue
        ret_path = os.path.join(sub, _LC_RETURN_P)
        if not os.path.isfile(ret_path):
            continue
        try:
            with files_mod.fopen(ret_path, "rb") as fp:
                record = payload_mod.load(fp)
        except Exception:  # pylint: disable=broad-except
            continue
        if not isinstance(record, dict) or "return" not in record:
            # Legacy v1: bare return value at the key.  Wrap into
            # the modern dict shape so the salt_cache get_jid path
            # treats it consistently.
            record = {"return": record}
        out_path = os.path.join(sub, _LC_OUT_P)
        if os.path.isfile(out_path):
            try:
                with files_mod.fopen(out_path, "rb") as fp:
                    record["out"] = payload_mod.load(fp)
            except Exception:  # pylint: disable=broad-except
                pass
        returns[fname] = record

    if dry_run:
        return True, len(returns)

    cache.store("jobs/loads", jid, load)
    if minions_list:
        cache.store("jobs/minions", jid, minions_list)
    if endtime is not None:
        cache.store("jobs/endtimes", jid, endtime)
    if nocache:
        cache.store("jobs/nocache", jid, True)
    for minion_id, record in returns.items():
        cache.store(f"jobs/returns/{jid}", minion_id, record)

    return True, len(returns)
