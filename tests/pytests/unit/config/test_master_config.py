import logging

import salt.config
from tests.support.mock import MagicMock, patch


def test_apply_no_cluster_id():
    defaults = salt.config.DEFAULT_MASTER_OPTS.copy()
    assert defaults["cluster_id"] is None

    overrides = {}

    opts = salt.config.apply_master_config(overrides, defaults)
    assert "cluster_id" in opts
    assert opts["cluster_id"] is None
    assert "cluster_pki_dir" in opts
    assert opts["cluster_pki_dir"] is None
    assert "cluster_pool_port" in opts
    assert opts["cluster_pool_port"] == 4520


def test_apply_default_for_cluster():
    defaults = salt.config.DEFAULT_MASTER_OPTS.copy()
    assert defaults["cluster_id"] is None

    overrides = {"cluster_id": "test-cluster"}

    opts = salt.config.apply_master_config(overrides, defaults)
    assert "cluster_id" in opts
    assert "test-cluster" == opts["cluster_id"]

    # the cluster pki dir defaults to pki_dir
    assert "cluster_pki_dir" in opts
    assert opts["pki_dir"] == opts["cluster_pki_dir"]

    # the cluster peers defaults to empty list
    assert "cluster_peers" in opts
    assert [] == opts["cluster_peers"]

    # the cluster pool port defaults to 4520
    assert "cluster_pool_port" in opts
    assert opts["cluster_pool_port"] == 4520


def test_apply_for_cluster():
    defaults = salt.config.DEFAULT_MASTER_OPTS.copy()
    assert defaults["cluster_id"] is None

    cluster_dir = "/tmp/cluster"
    overrides = {
        "cluster_id": "test-cluster",
        "cluster_peers": [
            "127.0.0.1",
            "127.0.0.3",
        ],
        "cluster_pki_dir": cluster_dir,
        "cluster_pool_port": 5500,
    }

    opts = salt.config.apply_master_config(overrides, defaults)
    assert "cluster_id" in opts
    assert "test-cluster" == opts["cluster_id"]

    # the cluster pki dir defaults to pki_dir
    assert "cluster_pki_dir" in opts
    assert cluster_dir == opts["cluster_pki_dir"]

    # the cluster pool port defaults to 4520
    assert "cluster_pool_port" in opts
    assert opts["cluster_pool_port"] == 5500

    # the cluster peers defaults to empty list
    assert "cluster_peers" in opts
    assert isinstance(opts["cluster_peers"], list)
    opts["cluster_peers"].sort()
    assert ["127.0.0.1", "127.0.0.3"] == opts["cluster_peers"]


def test_cluster_port_alias_warns_and_aliases_cluster_pool_port(caplog):
    """
    Regression for https://github.com/saltstack/salt/issues/69877.

    The Raft rewrite for master clustering accidentally read the peer-pool
    port from an undocumented ``cluster_port`` opt instead of the
    documented ``cluster_pool_port``. ``apply_master_config`` now accepts
    ``cluster_port`` as a soft-deprecated alias: it copies the value into
    ``cluster_pool_port`` (if the caller did not set that explicitly) and
    emits a deprecation warning.
    """
    defaults = salt.config.DEFAULT_MASTER_OPTS.copy()
    overrides = {"cluster_port": 6520}

    with caplog.at_level(logging.WARNING, logger="salt.config"):
        opts = salt.config.apply_master_config(overrides, defaults)

    assert opts["cluster_pool_port"] == 6520
    assert any(
        "cluster_port" in rec.message and "deprecated" in rec.message
        for rec in caplog.records
    ), f"expected deprecation warning; got: {[r.message for r in caplog.records]}"


def test_cluster_pool_port_wins_over_cluster_port_alias():
    """
    If both ``cluster_port`` and ``cluster_pool_port`` are set, the
    documented ``cluster_pool_port`` wins -- the alias is a soft landing
    for operators who happened to pick up the buggy name, not a co-equal
    setting.
    """
    defaults = salt.config.DEFAULT_MASTER_OPTS.copy()
    overrides = {"cluster_port": 55596, "cluster_pool_port": 6520}

    opts = salt.config.apply_master_config(overrides, defaults)
    assert opts["cluster_pool_port"] == 6520


def test___cli_path_is_expanded():
    defaults = salt.config.DEFAULT_MASTER_OPTS.copy()
    overrides = {}
    with patch(
        "salt.utils.path.expand", MagicMock(return_value="/path/to/testcli")
    ) as expand_mock:
        opts = salt.config.apply_master_config(overrides, defaults)
        assert expand_mock.called
        assert opts["__cli"] == "testcli"


def test_mminion_config_reuses_caller_grains(tmp_path):
    """
    ``mminion_config`` should reuse a grains dict the caller already
    computed instead of running ``salt.loader.grains`` again -- otherwise
    every ``MasterMinion`` instantiation (and there are many during
    ``salt-master`` startup) repeats the full grain refresh.  See #62168.
    """
    conf_file = tmp_path / "minion"
    conf_file.write_text("")
    caller_grains = {"os": "Fake", "fqdns": ["cached.example.com"]}
    overrides = {"conf_file": str(conf_file), "grains": caller_grains}
    with patch("salt.loader.grains") as loader_grains:
        opts = salt.config.mminion_config(str(conf_file), overrides)
    assert loader_grains.call_count == 0, (
        "salt.loader.grains should not be invoked when the caller already "
        "supplied a populated grains dict"
    )
    assert opts["grains"] is caller_grains


def test_mminion_config_computes_grains_when_caller_omits_them(tmp_path):
    """
    When no grains are provided, ``mminion_config`` must still compute
    them via ``salt.loader.grains`` so first-time startup works.
    """
    conf_file = tmp_path / "minion"
    conf_file.write_text("")
    overrides = {"conf_file": str(conf_file)}
    sentinel = {"os": "Sentinel"}
    with patch("salt.loader.grains", return_value=sentinel) as loader_grains:
        opts = salt.config.mminion_config(str(conf_file), overrides)
    assert loader_grains.call_count == 1
    assert opts["grains"] is sentinel


def test_apply_master_config_warns_on_resource_grains_ring_route(caplog):
    """
    [A6 regression]  Pre-A6 the runner-side gate in
    ``cluster.route_set`` caught an operator typing
    ``salt-run cluster.route_set data_type=resource_grains ring=...``
    but operators who wrote the same routing directly in master.conf
    bypassed the gate entirely.  Result: split durability (grain
    cache N-way, backing resource-registry 1-of-N).

    A6 adds a startup WARN at apply_master_config time when the
    merged ``cluster_cache_routing`` resolves ``resource_grains``
    through the same longest-prefix helper the dispatcher uses.
    """
    # [R3.1] reset the per-process once-set so a prior test's WARN
    # does not suppress this one.
    # Reset module-level dedup state if present (pre-R3.1 the attr
    # doesn't exist; the WARN will then fire on every call and the
    # length-1 assertion below fails -- the exact pre-fix behaviour
    # we want to catch).
    getattr(salt.config, "_WARNED_ROUTING_ONCE", set()).clear()
    defaults = salt.config.DEFAULT_MASTER_OPTS.copy()
    overrides = {"cluster_cache_routing": {"resource_grains": "ring"}}
    caplog.set_level(logging.WARNING, logger="salt.config")
    opts = salt.config.apply_master_config(overrides, defaults)
    # The merge keeps the explicit entry.
    assert opts["cluster_cache_routing"].get("resource_grains") == "ring"
    # A WARN names both the routing map and the bank.
    assert any(
        "resource_grains" in rec.message and "ring" in rec.message
        for rec in caplog.records
    ), f"no A6 WARN captured; records={[r.message for r in caplog.records]!r}"


def test_apply_master_config_warns_on_stale_flush_replication_combo(caplog):
    """
    [A12 regression]  P1.2 coupled cluster_cache_flush_replication
    to cluster_cache_replication (flush gate short-circuits when
    the write knob is False).  An operator who had the legal
    pre-P1.2 combo
    (cluster_cache_replication=False +
     cluster_cache_flush_replication=True)
    saw their flushes silently stop replicating on upgrade.  A12
    adds a one-time startup WARN so the operator discovers the
    semantic shift from their master log on first restart.
    """
    # [R3.1] reset the per-process once-set so a prior test's WARN
    # does not suppress this one.
    # Reset module-level dedup state if present (pre-R3.1 the attr
    # doesn't exist; the WARN will then fire on every call and the
    # length-1 assertion below fails -- the exact pre-fix behaviour
    # we want to catch).
    getattr(salt.config, "_WARNED_ROUTING_ONCE", set()).clear()
    defaults = salt.config.DEFAULT_MASTER_OPTS.copy()
    overrides = {
        "cluster_cache_replication": False,
        "cluster_cache_flush_replication": True,
    }
    caplog.set_level(logging.WARNING, logger="salt.config")
    salt.config.apply_master_config(overrides, defaults)
    assert any(
        "suppresses flush replication" in rec.message for rec in caplog.records
    ), f"no A12 combo WARN: {[r.message for r in caplog.records]!r}"


def test_apply_master_config_no_warn_on_unrelated_route(caplog):
    """
    [A6 negative control]  A routing table whose entries do NOT
    resolve ``resource_grains`` to ``ring`` must NOT warn.
    """
    defaults = salt.config.DEFAULT_MASTER_OPTS.copy()
    overrides = {"cluster_cache_routing": {"jobs": "ring"}}
    caplog.set_level(logging.WARNING, logger="salt.config")
    salt.config.apply_master_config(overrides, defaults)
    assert not any(
        "resource_grains" in rec.message and "ring" in rec.message
        for rec in caplog.records
    ), f"spurious A6 WARN: {[r.message for r in caplog.records]!r}"


def test_apply_master_config_warns_once_on_resource_grains_ring_route(caplog):
    """
    [R3.1 regression]  ``apply_master_config`` is invoked by every
    salt-run / salt-key / salt-call / salt-master subprocess.  Pre-R3.1
    both the A6 (resource_grains routed to ring) and A12 (stale
    flush-replication combo) WARNs emitted on every invocation --
    the "one-time startup WARN" claim in the fix report and changelog
    was false.

    R3.1 gates each WARN on a module-level fingerprint set.  The same
    offending config must emit the WARN at most once per process.
    When the config changes, the fingerprint changes and the WARN
    re-fires (verified by a separate test).
    """
    # Reset module state so a prior test in this file does not mask
    # the first-call WARN.
    # Reset module-level dedup state if present (pre-R3.1 the attr
    # doesn't exist; the WARN will then fire on every call and the
    # length-1 assertion below fails -- the exact pre-fix behaviour
    # we want to catch).
    getattr(salt.config, "_WARNED_ROUTING_ONCE", set()).clear()
    defaults = salt.config.DEFAULT_MASTER_OPTS.copy()
    overrides = {"cluster_cache_routing": {"resource_grains": "ring"}}
    caplog.set_level(logging.WARNING, logger="salt.config")

    # Three consecutive invocations with the identical offending opts
    # (simulating salt-run, salt-key, salt-call).
    for _ in range(3):
        salt.config.apply_master_config(overrides.copy(), defaults.copy())

    # Exactly ONE WARN total across the 3 invocations.
    matching = [
        rec
        for rec in caplog.records
        if "resource_grains" in rec.message and "ring" in rec.message
    ]
    assert len(matching) == 1, (
        f"A6 WARN should emit once across 3 invocations; got {len(matching)}: "
        f"{[r.message for r in matching]!r}"
    )


def test_apply_master_config_rewarns_when_routing_changes(caplog):
    """
    [R3.1 regression]  When an operator edits master.conf, the WARN
    must re-fire on the next invocation so they notice the new
    offending config.  Keyed on sorted repr of the routing dict.
    """
    # Reset module-level dedup state if present (pre-R3.1 the attr
    # doesn't exist; the WARN will then fire on every call and the
    # length-1 assertion below fails -- the exact pre-fix behaviour
    # we want to catch).
    getattr(salt.config, "_WARNED_ROUTING_ONCE", set()).clear()
    defaults = salt.config.DEFAULT_MASTER_OPTS.copy()
    caplog.set_level(logging.WARNING, logger="salt.config")

    # Pass 1a + 1b: same offending routing invoked twice (simulating
    # two salt-run invocations with the same master.conf).
    for _ in range(2):
        salt.config.apply_master_config(
            {"cluster_cache_routing": {"resource_grains": "ring"}},
            defaults.copy(),
        )
    # Pass 2a + 2b: DIFFERENT offending routing (operator added a
    # second bank-level entry but did not fix the resource_grains
    # one).  The merged routing dict's sorted repr now differs from
    # pass 1 so the fingerprint changes and the WARN fires once for
    # the new config.
    for _ in range(2):
        salt.config.apply_master_config(
            {
                "cluster_cache_routing": {
                    "resource_grains": "ring",
                    "jobs": "replicate",
                }
            },
            defaults.copy(),
        )

    matching = [
        rec
        for rec in caplog.records
        if "resource_grains" in rec.message and "ring" in rec.message
    ]
    # Post-fix: exactly 2 WARNs (one per distinct fingerprint, each
    # fingerprint invoked twice).  Pre-fix: 4 WARNs (one per call).
    assert len(matching) == 2, (
        f"A6 WARN should re-fire on config change once per fingerprint; "
        f"got {len(matching)}: {[r.message for r in matching]!r}"
    )


def test_apply_master_config_warns_once_on_stale_flush_replication_combo(caplog):
    """
    [R3.1 regression]  A12 stale-combo WARN must also be gated by
    the module-level warned-once set.  Three invocations with the
    identical combo emit the WARN once.
    """
    # Reset module-level dedup state if present (pre-R3.1 the attr
    # doesn't exist; the WARN will then fire on every call and the
    # length-1 assertion below fails -- the exact pre-fix behaviour
    # we want to catch).
    getattr(salt.config, "_WARNED_ROUTING_ONCE", set()).clear()
    defaults = salt.config.DEFAULT_MASTER_OPTS.copy()
    overrides = {
        "cluster_cache_replication": False,
        "cluster_cache_flush_replication": True,
    }
    caplog.set_level(logging.WARNING, logger="salt.config")
    for _ in range(3):
        salt.config.apply_master_config(overrides.copy(), defaults.copy())
    matching = [
        rec for rec in caplog.records if "suppresses flush replication" in rec.message
    ]
    assert len(matching) == 1, (
        f"A12 WARN should emit once across 3 invocations; got {len(matching)}: "
        f"{[r.message for r in matching]!r}"
    )
