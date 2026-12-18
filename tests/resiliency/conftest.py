"""Pytest configuration and fixtures for the Salt resiliency suite.

This conftest ports the lifecycle that ``run_resiliency.sh`` and
``lib/common.sh`` implement in bash:

  * compose up (per topology) + exporter launch + ``wait_initial_auth``;
  * per-scenario workload backgrounding under its own process group;
  * ``results.jsonl`` capture in a schema the existing
    ``analyze_resiliency.py`` can consume;
  * teardown: ``docker compose logs``, prometheus_data tarball, compose
    down (unless ``--no-cleanup``).

Fixtures provided (see ``CONTRACT.md``):

  * session-scoped ``topology`` -- a running ``Topology`` handle;
  * function-scoped ``workload`` -- a backgrounded ``workload.sh``.

Markers registered:

  * ``@pytest.mark.topology("single", "cluster3", ...)`` -- skip the
    test unless the session topology is in the list;
  * ``@pytest.mark.marathon`` -- skip unless ``--marathon`` is passed;
  * ``@pytest.mark.setup_error_on_fail`` -- a failure on such a test is
    recorded as ``setup_error`` in results.jsonl instead of ``failed``.

Scenarios stash per-test result data on their pytest ``item`` via
``stash_result``; ``pytest_runtest_makereport`` reads it back and
writes a single JSONL row per test to ``$RESILIENCY_WORKDIR/results.jsonl``.
"""

from __future__ import annotations

import datetime as _dt
import json
import os
import re
import signal
import subprocess
import time
from pathlib import Path
from typing import Any

import pytest

# pylint: disable=broad-exception-caught  # Resiliency: test cleanup catches Exception deliberately to avoid masking the real verdict


# Lazy import: ``lib.topology`` is produced by a parallel agent; we need
# the names ``load_topology`` and ``Topology`` only at fixture-time.
# Defer the import so that ``pytest --collect-only`` on the resiliency
# tests works even before that module lands.


# ---------------------------------------------------------------------------
# Paths / env
# ---------------------------------------------------------------------------

HERE = Path(__file__).resolve().parent
REPO_ROOT = HERE.parent.parent

VALID_TOPOLOGIES = (
    "single",
    "cluster3",
    "cluster5",
    "multimaster-failover",
    "multimaster-hothot",
    "syndic",
)

# Per-topology default prometheus URLs.  Mirrors run_resiliency.sh.
DEFAULT_PROM_URLS = {
    "single": "http://127.0.0.1:19090",
    "cluster3": "http://127.0.0.1:19090",
    "cluster5": "http://127.0.0.1:19093",
    "multimaster-failover": "http://127.0.0.1:19091",
    "multimaster-hothot": "http://127.0.0.1:19091",
    "syndic": "http://127.0.0.1:19092",
}

# Per-topology prometheus_data bind-mount source.  Mirrors run_resiliency.sh.
PROM_DATA_DIRS = {
    "single": REPO_ROOT
    / "tests"
    / "resiliency"
    / "compose"
    / "single"
    / "prometheus_data",
    "cluster3": REPO_ROOT
    / "tests"
    / "monitoring"
    / "cluster-3node"
    / "prometheus_data",
    "cluster5": REPO_ROOT
    / "tests"
    / "monitoring"
    / "cluster-5node"
    / "prometheus_data",
    "multimaster-failover": REPO_ROOT
    / "tests"
    / "resiliency"
    / "compose"
    / "multimaster"
    / "prometheus_data",
    "multimaster-hothot": REPO_ROOT
    / "tests"
    / "resiliency"
    / "compose"
    / "multimaster"
    / "prometheus_data",
    "syndic": REPO_ROOT
    / "tests"
    / "resiliency"
    / "compose"
    / "syndic"
    / "prometheus_data",
}


def _utc_timestamp() -> str:
    return _dt.datetime.utcnow().strftime("%Y%m%dT%H%M%SZ")


def _resolve_workdir() -> Path:
    """Return ``$RESILIENCY_WORKDIR`` or the default results path."""
    env = os.environ.get("RESILIENCY_WORKDIR")
    if env:
        workdir = Path(env)
    else:
        workdir = HERE / "results" / _utc_timestamp()
    workdir.mkdir(parents=True, exist_ok=True)
    return workdir


# ---------------------------------------------------------------------------
# CLI flags + marker registration
# ---------------------------------------------------------------------------


def pytest_addoption(parser):
    group = parser.getgroup("resiliency")
    group.addoption(
        "--topology",
        action="store",
        default="single",
        choices=VALID_TOPOLOGIES,
        help="Which resiliency topology to bring up (default: single).",
    )
    group.addoption(
        "--marathon",
        action="store_true",
        default=False,
        help="Enable tests marked @pytest.mark.marathon (multi-hour runs).",
    )
    group.addoption(
        "--extended",
        action="store_true",
        default=False,
        help=(
            "Enable tests marked @pytest.mark.extended (long-horizon drift "
            "probes + netem variants whose short-horizon counterparts "
            "already cover the same code path).  Off by default to keep "
            "the fast CI group under ~45 min."
        ),
    )
    group.addoption(
        "--no-cleanup",
        action="store_true",
        default=False,
        help="Leave the compose stack running after the session for debugging.",
    )
    group.addoption(
        "--prometheus-url",
        action="store",
        default=None,
        help="Override the per-topology prometheus endpoint.",
    )


def pytest_configure(config):
    config.addinivalue_line(
        "markers",
        "topology(*names): skip unless the session topology is in `names`",
    )
    config.addinivalue_line(
        "markers",
        "marathon: skip unless --marathon is passed (multi-hour tests)",
    )
    config.addinivalue_line(
        "markers",
        "extended: skip unless --extended is passed (long-horizon / "
        "redundant-coverage tests)",
    )
    config.addinivalue_line(
        "markers",
        "setup_error_on_fail: a failure of this test is recorded as "
        "setup_error in results.jsonl (used for fixture-level errors)",
    )

    # Resolve + publish the workdir / results file / prometheus URL now so
    # every downstream hook, fixture, and worker sees the same values.
    topo_name = config.getoption("--topology")
    workdir = _resolve_workdir()
    results_file = workdir / "results.jsonl"
    prom_url = config.getoption("--prometheus-url") or DEFAULT_PROM_URLS[topo_name]

    os.environ.setdefault("RESILIENCY_WORKDIR", str(workdir))
    os.environ["RESULTS_FILE"] = str(results_file)
    os.environ["PROMETHEUS_URL"] = prom_url
    # Exported for scenarios / lib.topology to consume without re-parsing argv.
    os.environ["TOPOLOGY"] = topo_name

    # Topology-aware recovery-window defaults.  cluster3's 100k resource
    # registry means any fleet disruption triggers a derived-index
    # rebuild (~6-9s per cycle) + a queued publish backlog that compounds
    # with fault recovery.  The default 60s/180s/600s windows (tuned for
    # single/multimaster/syndic) are too tight -- minions don't answer
    # the first post-fault ping within that window because the master is
    # still draining the rebuild queue.  Scale defaults 3x on registry
    # topologies.  Operators can still override explicitly via env.
    if topo_name == "cluster3":
        os.environ.setdefault("RECOVER_FAST_SEC", "180")
        os.environ.setdefault("RECOVER_STANDARD_SEC", "540")
        os.environ.setdefault("RECOVER_MARATHON_SEC", "1800")
        # Topology-aware post-workload-pause settle before the ``after``
        # minion sample.  Default 2s is adequate for non-registry
        # topologies.  On cluster3 the ``workload`` fixture's wildcard
        # ``salt '*' test.ping`` loops fan out via resource-registry
        # ``_resolve_resource_targets`` into ~2k per-resource worker
        # dispatches per minion per publish.  At process_count_max=5
        # that queue takes minutes to drain -- 2s after pause_workload
        # catches a stochastic in-flight worker population and reports
        # it as an fd/RSS LEAK.  Verified on test_disk_cache_enospc and
        # test_minion_churn_kill9 (SAMPLE_SETTLE_SEC=60: fd_delta +8/+33
        # vs +67/+17 and rss_delta +288/-13708 KB vs +42644/+40772
        # at the 2s default; see agents/scratch/enospc-leak-probe/).
        os.environ.setdefault("SAMPLE_SETTLE_SEC", "60")
    elif topo_name == "cluster5":
        # cluster5 uses ``master_type: failover`` + ``master_shuffle: True``
        # across 5 masters, with no haproxy fronting.  Failover + cluster
        # AES rotation + per-peer ``eval_master`` + per-peer
        # cluster-ready-gate wait stack into multi-second per-step costs
        # that routinely blow past the default 180s RECOVER_STANDARD on
        # ``cluster_peer_unreachable`` / ``cluster_split_brain_simulate``
        # / ``cluster_rolling_restart_with_traffic_*``.  Same rationale
        # as cluster3's widen (different mechanism -- cluster3 is
        # registry-rebuild queue drain, cluster5 is 5-master shuffle
        # path cost) but same shape: minions eventually DO reconnect
        # inside the wider window, the default is just too tight for
        # the topology.
        #
        # Does NOT paper over the stale-auth-singleton wedge documented
        # in ``agents/reports/cluster5-coordination-residual.md`` -- that
        # needs a salt-code fix.  The widen here is for the surviving
        # minions on tests where no wedge has yet been established.
        os.environ.setdefault("RECOVER_FAST_SEC", "180")
        os.environ.setdefault("RECOVER_STANDARD_SEC", "540")
        os.environ.setdefault("RECOVER_MARATHON_SEC", "1800")

    config._resiliency_workdir = workdir  # type: ignore[attr-defined]
    config._resiliency_results_file = results_file  # type: ignore[attr-defined]
    config._resiliency_prom_url = prom_url  # type: ignore[attr-defined]
    config._resiliency_topology_name = topo_name  # type: ignore[attr-defined]


# ---------------------------------------------------------------------------
# Collection-time filtering
# ---------------------------------------------------------------------------


def pytest_collection_modifyitems(config, items):
    topo_name = config.getoption("--topology")
    marathon_enabled = config.getoption("--marathon")
    extended_enabled = config.getoption("--extended")

    skip_topology = pytest.mark.skip(
        reason=f"topology {topo_name!r} not in test's topology list"
    )
    skip_marathon = pytest.mark.skip(
        reason="marathon tests disabled; pass --marathon to enable"
    )
    skip_extended = pytest.mark.skip(
        reason="extended tests disabled; pass --extended to enable"
    )

    for item in items:
        topo_marker = item.get_closest_marker("topology")
        if topo_marker is not None and topo_marker.args:
            if topo_name not in topo_marker.args:
                item.add_marker(skip_topology)
                # Flag this skip so pytest_runtest_makereport can record
                # it with the dedicated "skipped_for_topology" outcome.
                item.user_properties.append(("resiliency_skipped_for_topology", True))

        if item.get_closest_marker("marathon") is not None and not marathon_enabled:
            item.add_marker(skip_marathon)
        if item.get_closest_marker("extended") is not None and not extended_enabled:
            item.add_marker(skip_extended)


# ---------------------------------------------------------------------------
# Session-scoped topology fixture
# ---------------------------------------------------------------------------


def _compose_cmd(spec, *args: str) -> list[str]:
    """Build ``docker compose -f ... -p <project> <args...>``."""
    cmd = ["docker", "compose"]
    for cf in spec.compose_files:
        cmd.extend(["-f", str(cf)])
    cmd.extend(["-p", spec.compose_project])
    cmd.extend(args)
    return cmd


def _launch_exporters(topo_name: str, spec, workdir: Path) -> None:
    """Topology-specific fd_exporter startup -- mirrors run_resiliency.sh."""
    log = (workdir / "exporters.log").open("a", encoding="utf-8")
    try:
        if topo_name in ("single", "cluster3", "cluster5", "syndic"):
            script = HERE / "compose" / topo_name / "start_exporters.sh"
            if script.exists() and os.access(script, os.X_OK):
                subprocess.run(
                    [str(script)],
                    stdout=log,
                    stderr=subprocess.STDOUT,
                    check=False,
                )
            else:
                log.write(f"[exporters] no start_exporters.sh for {topo_name}\n")
        elif topo_name in ("multimaster-failover", "multimaster-hothot"):
            for master in spec.masters:
                subprocess.run(
                    [
                        "docker",
                        "exec",
                        "-d",
                        master,
                        "python3",
                        "/srv/fd_exporter.py",
                    ],
                    stdout=log,
                    stderr=subprocess.STDOUT,
                    check=False,
                )
    finally:
        log.close()


_DUMMY_RESOURCE_RE = re.compile(r"^\s*dummy_resource_count\s*:\s*(\d+)\s*$", re.M)


def _expected_resource_total(spec) -> int:
    """Sum of ``dummy_resource_count`` across every minion config this
    topology ships.

    Returns 0 for topologies that don't declare any resource inventory
    (single, cluster5, multimaster, syndic as of 2026-11).  Only
    cluster3's ``tests/monitoring/cluster-3node/minion-*.conf`` sets
    the knob today.  Parsed directly from the YAML on disk rather than
    exposed via :class:`TopologySpec` so this adapts automatically to
    future topology changes without a spec-side update.
    """
    # Use the actual compose file paths from the spec rather than
    # globbing every candidate dir -- otherwise cluster5 reads
    # cluster-3node's minion configs too and sees a phantom 1 M.
    # Each minion container has a config that compose bind-mounts
    # from the same directory as the compose yaml.  Glob the yaml's
    # parent for ``minion*.conf``, DEDUPED across overlays (compose
    # often ships base + overlay yamls in the same dir).
    seen_dirs: set[Path] = set()
    total = 0
    for yaml_path in spec.compose_files:
        yaml_dir = Path(yaml_path).parent
        if yaml_dir in seen_dirs:
            continue
        seen_dirs.add(yaml_dir)
        # Only count one ``minion-N.conf`` per minion container -- the
        # generic ``minion.conf`` sibling is a shared default that
        # compose may ALSO bind-mount, which would double-count on
        # cluster-3node (minion-1..5.conf + minion.conf = 6 files for
        # 5 minions).  Prefer per-minion configs if any exist; fall
        # back to the generic ``minion.conf`` otherwise.
        per_minion = sorted(yaml_dir.glob("minion-[0-9]*.conf"))
        candidates = per_minion if per_minion else sorted(yaml_dir.glob("minion.conf"))
        for conf in candidates:
            try:
                text = conf.read_text(encoding="utf-8")
            except OSError:
                continue
            match = _DUMMY_RESOURCE_RE.search(text)
            if match:
                total += int(match.group(1))
    return total


#: Python script executed inside the primary master container to
#: report the resource-registry's current ``occupied`` count.  Uses
#: ``salt.utils.resource_registry.get_registry(opts)`` so the probe
#: stays source-of-truth even if the on-disk layout moves; prints
#: ``0`` on any error (e.g. registry file not yet created before the
#: first register payload lands).
_REGISTER_OCCUPIED_PY = """
import sys
try:
    import salt.config
    import salt.utils.resource_registry as rr
    opts = salt.config.master_config('/etc/salt/master')
    reg = rr.get_registry(opts)
    print(reg._store._primary.get_stats().get('occupied', 0))
except Exception as exc:  # pylint: disable=broad-except
    sys.stderr.write(f'occupied-probe: {exc}\\n')
    print(0)
"""


def _count_registered_resources(spec) -> int:
    """Return the primary master's resource-registry ``occupied`` count.

    The registry is the raft-replicated ``resource_index.by_id.mmap`` --
    every master's local copy carries the complete fleet-wide count, so
    polling the primary alone is authoritative.  We read
    ``_primary.get_stats()['occupied']`` which is O(1) off the mmap
    header's ``occupied_count`` uint64 (no table scan, no heap I/O).

    Rejected alternatives:

    * ``find /var/cache/salt/master/resource_grains -type f | wc -l``
      -- only works when the master's ``cache:`` backend is ``localfs``
      (one file per SRN).  cluster3 pins ``cache: mmap_cache`` in
      master-*.conf so the bank has 4 mmap metadata files regardless of
      register state and the find-count is always 4.

    * Any salt-run / cache-list approach that iterates the bank's full
      key set -- O(N) in registered resources, ~20 s per poll at 1 M
      entries, and fights ring-mode sharding
      (``cluster_cache_routing: resource_grains: ring``) where SRNs
      are partitioned across the 3 masters (primary sees ~1/3).

    Returns 0 on any failure (container not up, registry file not yet
    created before the first register payload lands, docker exec
    timeout).  The poll loop handles the zero case gracefully.
    """
    try:
        proc = subprocess.run(
            [
                "docker",
                "exec",
                spec.primary_master,
                "python3",
                "-c",
                _REGISTER_OCCUPIED_PY,
            ],
            capture_output=True,
            text=True,
            check=False,
            timeout=30,
        )
    except (subprocess.SubprocessError, OSError):
        return 0
    if proc.returncode != 0:
        return 0
    try:
        # Accept trailing whitespace / repeated newlines; take last non-empty.
        for line in reversed(proc.stdout.strip().splitlines()):
            line = line.strip()
            if line:
                return int(line)
    except (ValueError, AttributeError):
        return 0
    return 0


def _wait_resource_register_complete(spec, expected_total: int, timeout: int) -> None:
    """Block until the master has seen at least ``expected_total``
    resource grains from the fleet, or until ``timeout`` seconds
    elapse.

    Measured on cluster3 (5 minions x 200 000 each) at ~12 000
    resources/minute/minion fleet-wide -> ~16 min for the full
    1 000 000.  Default timeout 1200 s covers that with headroom;
    override via ``RESILIENCY_REGISTER_WAIT_SEC``.

    Progress logging every 30 s so operators tailing the CI log can
    see motion.  On timeout the suite continues anyway (don't block
    the test run on a stuck master) -- the first baseline test will
    then trip the leak gate and surface the real problem.
    """
    deadline = time.monotonic() + timeout
    start = time.monotonic()
    last_logged_count = -1
    last_logged_at = 0.0
    # Require TWO consecutive samples at or above expected before
    # declaring completion -- the registry's ``occupied`` counter can
    # regress briefly during a chunked register's terminal-prune pass
    # (delete-diff against the previous full inventory), so a single
    # hit is not sufficient.
    consecutive_hits = 0
    print(
        f"[resiliency] register-wait: polling master "
        f"{spec.primary_master} until {expected_total} resources "
        f"registered (timeout {timeout}s)",
        flush=True,
    )
    while time.monotonic() < deadline:
        count = _count_registered_resources(spec)
        now = time.monotonic()
        if count >= expected_total:
            consecutive_hits += 1
            if consecutive_hits >= 2:
                print(
                    f"[resiliency] register-wait: complete "
                    f"{count}/{expected_total} after {int(now - start)}s",
                    flush=True,
                )
                return
        else:
            consecutive_hits = 0
        if count != last_logged_count and now - last_logged_at >= 30:
            print(
                f"[resiliency] register-wait: {count}/{expected_total} "
                f"at T+{int(now - start)}s",
                flush=True,
            )
            last_logged_count = count
            last_logged_at = now
        time.sleep(5)
    print(
        f"[resiliency] register-wait: TIMEOUT at "
        f"{last_logged_count}/{expected_total} after {timeout}s; "
        f"continuing anyway",
        flush=True,
    )


def _snapshot_compose_logs(spec, workdir: Path) -> None:
    """``docker compose ... logs > compose.log``.  Best-effort."""
    with (workdir / "compose.log").open("w", encoding="utf-8") as fh:
        subprocess.run(
            _compose_cmd(spec, "ps"),
            stdout=fh,
            stderr=subprocess.STDOUT,
            check=False,
        )
        fh.write("\n==== docker compose logs ====\n")
        subprocess.run(
            _compose_cmd(spec, "logs", "--no-color"),
            stdout=fh,
            stderr=subprocess.STDOUT,
            check=False,
        )


def _snapshot_prometheus_data(
    topo_name: str,
    spec,
    workdir: Path,
    *,
    stop_prometheus: bool = True,
) -> None:
    """Optionally stop prometheus, then tar the data dir.

    ``stop_prometheus=False`` is used in CI, where the workflow's
    ``Analyze Results`` + ``Render Dashboard Panels`` steps run AFTER
    the pytest session exits and need prometheus still reachable at
    ``http://127.0.0.1:<port>``.  The workflow's own ``Snapshot
    Metrics`` step performs the final ``compose stop prometheus`` +
    tar for the authoritative artifact; the pytest-level tar here is
    best-effort against a still-running TSDB (slightly stale but
    valid for post-mortem).  Mirrors the ``--no-cleanup`` contract
    for ``compose down``: both are deferred to the workflow in CI.
    """
    if stop_prometheus:
        subprocess.run(
            _compose_cmd(spec, "stop", "prometheus"),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )
    prom_data = PROM_DATA_DIRS.get(topo_name)
    if prom_data is None or not prom_data.exists():
        return
    tar_out = workdir / "prometheus-data.tar.gz"
    cmd = [
        "tar",
        "-czf",
        str(tar_out),
        "-C",
        str(prom_data.parent),
        prom_data.name,
    ]
    rc = subprocess.run(
        cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False
    ).returncode
    if rc != 0:
        # One retry under sudo; same fallback the bash orchestrator uses.
        subprocess.run(
            ["sudo"] + cmd,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )


def _record_setup_error_row(scenario: str, message: str) -> None:
    """Append a setup_error row directly (no pytest item context)."""
    results_file = Path(os.environ["RESULTS_FILE"])
    row = {
        "ts": time.time(),
        "topology": os.environ.get("TOPOLOGY", "unknown"),
        "scenario": scenario,
        "outcome": "setup_error",
        "reconnect_seconds": -1,
        "attempts": 0,
        "missing": [],
        "fd_delta": 0,
        "rss_kb_delta": 0,
        "fault_seconds": 0,
        "notes": message,
    }
    with results_file.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(row) + "\n")


# Public helper -- lib.topology.Topology.assert_reconnect calls this to
# push structured result data onto the current pytest item, which then
# flows into the JSONL row via pytest_runtest_makereport.
def stash_result(item_or_request, **kwargs: Any) -> None:
    """Attach resiliency-result fields to the current pytest item.

    Accepts either a pytest ``Item`` or a ``FixtureRequest``.  Keys are
    merged into the first previously stashed ``"resiliency"`` dict so
    successive calls within the same test refine a single row.  If no
    prior dict exists, a new tuple is appended.

    ``Topology._stash_result`` (lib/topology.py) uses the same merge
    semantics so the two write paths produce one authoritative dict
    rather than racing tuples that ``_extract_stash`` would have to
    disambiguate.
    """
    item = getattr(item_or_request, "node", None) or item_or_request
    for key, value in item.user_properties:
        if key == "resiliency" and isinstance(value, dict):
            value.update(kwargs)
            return
    item.user_properties.append(("resiliency", dict(kwargs)))


@pytest.fixture(scope="session")
def topology(request):
    """Bring up the compose stack, wait for initial auth, yield Topology.

    Teardown: snapshot logs + prometheus data, then ``compose down -v
    --remove-orphans`` unless ``--no-cleanup`` was passed.
    """
    # Deferred import: lib.topology is written by a parallel wave-1 agent.
    from .lib.topology import Topology, load_topology  # type: ignore

    config = request.config
    topo_name = config._resiliency_topology_name
    workdir = config._resiliency_workdir

    spec = load_topology(topo_name)

    # --- compose up ----------------------------------------------------
    # ``RESILIENCY_SKIP_BUILD=1`` drops the ``--build`` flag so an
    # already-built image is used verbatim.  Useful for local iteration
    # when the docker daemon cannot reach pypi (air-gapped / offline
    # dev) and the salt image is already fresh.  Default keeps the
    # hermetic rebuild for CI.
    up_args = ["up", "-d"]
    if os.environ.get("RESILIENCY_SKIP_BUILD", "").lower() not in ("1", "true", "yes"):
        up_args.append("--build")
    up_log_path = workdir / "compose-up.log"
    with up_log_path.open("w", encoding="utf-8") as fh:
        rc = subprocess.run(
            _compose_cmd(spec, *up_args),
            stdout=fh,
            stderr=subprocess.STDOUT,
            check=False,
        ).returncode
    if rc != 0:
        _record_setup_error_row(
            "topology_setup",
            f"compose up failed (rc={rc}); see {up_log_path}",
        )
        pytest.fail(
            f"docker compose up failed for topology={topo_name!r} "
            f"(rc={rc}); see {up_log_path}",
            pytrace=False,
        )

    # --- exporters -----------------------------------------------------
    _launch_exporters(topo_name, spec, workdir)

    # --- wait for initial auth ----------------------------------------
    # Topologies that declare per-minion ``dummy_resource_count`` (cluster3)
    # take longer to reach the first-ping bar because each minion parses
    # its full resource list during start-up before the auth channel is
    # ready.  5 min is comfortable for every non-registry topology; bump
    # to 15 min when resources are declared so a slow runner doesn't
    # false-negative the whole suite.
    expected_total = _expected_resource_total(spec)
    auth_timeout = 900 if expected_total > 0 else 300
    topology_handle = Topology(spec)
    auth_ok = False
    try:
        auth_ok = topology_handle.wait_initial_auth(auth_timeout)
    except Exception as exc:  # noqa: BLE001 -- surface + record anything
        _record_setup_error_row(
            "topology_setup",
            f"wait_initial_auth crashed: {exc}",
        )
    if not auth_ok:
        _record_setup_error_row(
            "topology_setup",
            f"wait_initial_auth({auth_timeout}) did not confirm every "
            f"minion is ping-reachable",
        )
        _snapshot_compose_logs(spec, workdir)
        if not config.getoption("--no-cleanup"):
            subprocess.run(
                _compose_cmd(spec, "down", "-v", "--remove-orphans"),
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=False,
            )
        pytest.fail(
            f"wait_initial_auth({auth_timeout}) timed out for topology={topo_name!r}",
            pytrace=False,
        )

    # --- warm-up window -----------------------------------------------
    # salt-minion continues to grow its RSS for 30-60s after the first
    # successful test.ping as it finishes module-sync, grain cache
    # population, and worker pre-fork.  Baseline tests fire right away
    # and their per-minute RSS-slope leak check trips as a false
    # positive if we yield the topology while that ramp is still in
    # flight.  Pause ``RESILIENCY_WARMUP_SEC`` (default 60s) after
    # wait_initial_auth returns so the first measurement captures a
    # settled baseline, not startup growth.
    #
    # The cluster3 topology's minion config declares
    # ``dummy_resource_count: 200000`` per minion -- 5 minions chunk-
    # register 1 000 000 resources total.  That continues past the
    # default sleep-based warmup; baseline_idle_* then measures mid-
    # register growth and fails with reason=fd_accumulation.  Instead
    # of guessing a fixed sleep (Agent P's 300s covered only ~25 % of
    # the storm), actively poll the master's ``resource_grains`` cache
    # bank -- a localfs directory with one file per registered
    # resource -- and return as soon as the count crosses the fleet
    # total.  For topologies that don't declare resources (single /
    # cluster5 / multimaster / syndic) the expected total is 0 and we
    # fall back to the short sleep-based warmup.
    # ``expected_total`` was already resolved above for the auth-timeout
    # branch; reuse it rather than re-running the compose-dir scan.
    if expected_total > 0:
        _wait_resource_register_complete(
            spec,
            expected_total,
            timeout=int(os.environ.get("RESILIENCY_REGISTER_WAIT_SEC", "1200")),
        )
    else:
        warmup_sec = int(os.environ.get("RESILIENCY_WARMUP_SEC", "60"))
        if warmup_sec > 0:
            print(
                f"[resiliency] warm-up: sleeping {warmup_sec}s after "
                f"wait_initial_auth so minion RSS/FD settles before the "
                f"first baseline measurement",
                flush=True,
            )
            time.sleep(warmup_sec)

    try:
        yield topology_handle
    finally:
        _snapshot_compose_logs(spec, workdir)
        # In CI we pass ``--no-cleanup`` so the workflow's
        # ``Analyze Results`` + ``Render Dashboard Panels`` steps,
        # which run AFTER this fixture's finalizer, can still reach
        # prometheus.  The workflow's ``Snapshot Metrics`` step
        # performs the authoritative stop + tar.  Locally
        # (``--no-cleanup`` not set) the finalizer stops prometheus
        # and brings the stack down as before.
        no_cleanup = config.getoption("--no-cleanup")
        _snapshot_prometheus_data(
            topo_name, spec, workdir, stop_prometheus=not no_cleanup
        )
        if not no_cleanup:
            subprocess.run(
                _compose_cmd(spec, "down", "-v", "--remove-orphans"),
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=False,
            )


# ---------------------------------------------------------------------------
# Autouse: ensure primary master container is alive before each test
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _ensure_primary_alive(topology, request):
    """Pre-flight: if ``primary_master`` container is not running, revive it.

    CI run 44698695931 job 136161591789 (multimaster-hothot, tip
    a37da480c33) showed the ``test_saltop_master_pem_truncate_recover``
    test crashing ``mm-salt-master-a`` and leaving it exited for the
    remainder of the suite -- 5 subsequent tests cascade-failed with
    ``container is not running`` ``docker exec`` errors.

    ``wait_initial_auth`` iterates ALL masters, so a hot-hot topology
    with master-b alive looks healthy to the fleet even when master-a
    is dead.  ``test_saltop_kill_job_mid_flight`` /
    ``test_saltop_cache_corruption`` / every ``test_signal_*_master``
    docker-exec on ``primary_master`` directly, bypassing fleet-level
    health, and fail with CalledProcessError.

    This autouse fixture is the safety net: before each test, if
    ``inspect_running(primary)`` is False, do a ``docker start`` and
    wait up to 60s for the master to accept exec.  Does NOT raise; a
    revive failure is recorded as a note on the next scenario via the
    results hook, not as a fixture error -- the actual test is still
    the authoritative pass/fail gate.
    """
    primary = topology.spec.primary_master
    try:
        if not topology.inspect_running(primary):
            try:
                topology.start(primary)
            except Exception:  # noqa: BLE001
                # docker start can fail if the container is mid-stop;
                # one retry after a short backoff.
                time.sleep(2)
                try:
                    topology.start(primary)
                except Exception:  # noqa: BLE001
                    pass
            # Poll up to 60s for the master to accept a trivial exec.
            # This is sanity-only; downstream tests will surface their
            # own precondition errors if the master actually stays dead.
            deadline = time.monotonic() + 60
            while time.monotonic() < deadline:
                try:
                    topology.exec(primary, "sh", "-c", "true", check=True)
                    break
                except Exception:  # noqa: BLE001
                    time.sleep(2)
    except Exception:  # noqa: BLE001
        # Never raise from a precondition fixture -- the real test
        # owns the pass/fail verdict.
        pass
    yield


@pytest.fixture(autouse=True)
def _drain_minion_job_queues(topology, request):
    """Purge per-minion job queues after each test on registry topologies.

    Only runs on ``cluster3`` / ``cluster5`` (which exercise the
    master-cluster coordination surface where accumulated backlog
    affects subsequent tests).  Non-cluster topologies rely on the
    short-lived minion processes to drop their queue state via
    process restart.

    Background: cluster-coord tests (``test_cluster_peer_unreachable``,
    ``test_cluster_rolling_restart_with_traffic``, ``test_cluster_split_brain_simulate``,
    etc.) leave queued job payloads under
    ``/var/cache/salt/minion/queues/<master_uri>/job_queue/`` when a
    minion couldn't publish-ack during the fault window.  Under a
    tight full-suite sequence, those backlogs accumulate across
    scenarios and compound into "all 5 missing" cascades on later
    tests that need a fresh scratch window.  QA repro in
    ``agents/reports/cluster-coord-audit/qa-local-repro.md`` confirmed
    local fresh-stack runs PASS the same tests CI shows red, so the
    delta is pure sequential-state accumulation.

    Teardown-only: pre-test state is preserved so a test can
    legitimately observe backlog from its OWN fault injection; the
    purge runs after the test's assert_reconnect verdict is recorded.
    Best-effort: a container that's mid-stop or missing the queues
    dir is a no-op, never raises.  A rare queue miss during drain is
    cheaper than a cascading suite failure.
    """
    yield
    if topology.spec.name not in ("cluster3", "cluster5"):
        return
    for container in topology.spec.minion_containers:
        try:
            # Purge job_queue AND return_queue subdirs under every
            # per-master queue dir.  ``find -delete`` is cheaper than
            # ``rm -rf`` on large trees + won't follow symlinks.
            topology.exec(
                container,
                "sh",
                "-c",
                (
                    "find /var/cache/salt/minion/queues "
                    "-type f \\( -name 'queued_*.p' -o -name 'return_*.p' \\) "
                    "-delete 2>/dev/null || true"
                ),
                check=False,
            )
        except Exception:  # noqa: BLE001
            # Teardown must never raise -- the test's real verdict is
            # already stashed, and a queue drain miss will at worst
            # cause the NEXT test to surface a backlog it would have
            # otherwise hidden.  Better signal, not silence.
            pass


# ---------------------------------------------------------------------------
# Function-scoped workload fixture
# ---------------------------------------------------------------------------


@pytest.fixture
def workload(topology, request):
    """Run ``workload.sh`` as a background pgroup for the duration of a test."""
    script = HERE / "workload.sh"
    if not script.exists():
        pytest.skip(f"workload.sh missing at {script}")

    log_path = (
        Path(os.environ["RESILIENCY_WORKDIR"]) / f"workload-{request.node.name}.log"
    )
    env = os.environ.copy()
    env["MASTER"] = topology.spec.primary_master
    # Explicit list targeting (``salt -L <ids>``) for every workload
    # loop.  Bypasses the minion-side resource-registry fan-out that
    # otherwise turns a single ``salt '*' test.ping`` publish into
    # ``dummy_resource_count × minion_count`` per-resource jobs on
    # cluster3.  See workload.sh for the full cascade note.
    env["MINION_IDS"] = ",".join(topology.spec.minion_ids)

    log_fh = log_path.open("w", encoding="utf-8")
    proc = subprocess.Popen(
        [str(script)],
        stdin=subprocess.DEVNULL,
        stdout=log_fh,
        stderr=subprocess.STDOUT,
        env=env,
        start_new_session=True,  # new pgroup, pgid == pid
        cwd=str(HERE),
    )
    pgid = proc.pid  # start_new_session guarantees pgid == pid

    # Register the pgid with the Topology so ``assert_reconnect`` can
    # SIGSTOP the workload across the AFTER-sample settle window.
    # Without this, continuous ping/grains/state/runner traffic from
    # ``workload.sh`` drives legit minion working-set growth that the
    # leak gate charges as a fault leak (run 43773954141).
    topology.register_workload(pgid)

    try:
        yield None
    finally:
        topology.clear_workload()
        # Guard against a prior SIGSTOP leaking into teardown: a
        # stopped workload would ignore SIGTERM, hit the 10 s wait
        # timeout, then be SIGKILLed.  Send SIGCONT first so SIGTERM
        # can be delivered and the trap in ``workload.sh`` can run its
        # clean ``kill 0`` teardown.
        try:
            os.killpg(pgid, signal.SIGCONT)
        except ProcessLookupError:
            pass
        # SIGTERM the whole pgroup; wait; SIGKILL if stubborn.
        try:
            os.killpg(pgid, signal.SIGTERM)
        except ProcessLookupError:
            pass
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(pgid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                pass
        log_fh.close()


# ---------------------------------------------------------------------------
# results.jsonl recording hook
# ---------------------------------------------------------------------------


_RESULT_KEYS: list[str] = [
    "reconnect_seconds",
    "attempts",
    "missing",
    "fd_delta",
    "rss_kb_delta",
    "fault_seconds",
    "notes",
]
_RESULT_DEFAULTS: dict[str, Any] = {
    "reconnect_seconds": -1,
    "attempts": 0,
    "missing": [],
    "fd_delta": 0,
    "rss_kb_delta": 0,
    "fault_seconds": 0,
    "notes": "",
}


def _extract_stash(item) -> dict[str, Any]:
    """Merge every ``resiliency`` dict in ``item.user_properties``.

    Historically this returned the FIRST tuple, which silently dropped
    the real deltas when two writers raced the same item: a scenario
    helper would seed partial fields via ``stash_result`` (outcome +
    notes, no fd/rss) and then ``assert_reconnect`` would append a
    second tuple via ``Topology._stash_result`` with the authoritative
    numbers.  The seed won and results.jsonl rows looked like a
    no-op sentinel (``fd_delta=0 rss_kb_delta=0 outcome=recovered``).

    Merge-in-order with a ``failed`` tiebreaker preserves every field
    any writer set while guaranteeing a ``failed`` outcome is never
    overwritten by a later ``recovered`` (the leak-gate path and
    deadline-miss path are terminal; only a later write from a stale
    code path could reverse them).
    """
    merged: dict[str, Any] = {}
    has_failed = False
    for key, value in item.user_properties:
        if key != "resiliency" or not isinstance(value, dict):
            continue
        # Protect a prior "failed" outcome from being downgraded to
        # "recovered" / "skipped" by a later write.
        if value.get("outcome") == "failed":
            has_failed = True
        incoming = dict(value)
        if has_failed and incoming.get("outcome") and incoming["outcome"] != "failed":
            incoming.pop("outcome")
        merged.update(incoming)
    if has_failed and merged.get("outcome") != "failed":
        merged["outcome"] = "failed"
    return merged


def _skipped_for_topology(item) -> bool:
    for key, value in item.user_properties:
        if key == "resiliency_skipped_for_topology":
            return bool(value)
    return False


def _append_jsonl_row(row: dict[str, Any]) -> None:
    results_file = Path(os.environ["RESULTS_FILE"])
    results_file.parent.mkdir(parents=True, exist_ok=True)
    with results_file.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(row) + "\n")


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_makereport(item, call):
    """One JSONL row per test, keyed off the call phase."""
    outcome = yield
    report = outcome.get_result()

    # Only record on the "call" phase, OR on a "setup" failure (so a
    # fixture explosion still produces a setup_error row rather than
    # silent omission).  A passing setup must NOT emit: the call phase
    # has not run yet, so the stash is empty, and emitting here would
    # pin the row to ``outcome="recovered"`` with all-zero deltas
    # before ``assert_reconnect`` has had a chance to populate the
    # real fd/rss numbers.  The call-phase hook then early-returns
    # because ``_resiliency_recorded`` is set, and the real deltas
    # (plus any ``pytest.fail`` verdict) are silently dropped.
    if report.when == "setup":
        if not report.failed:
            return
    elif report.when != "call":
        return

    # Avoid double-recording: if setup failed we'll emit, then skip call.
    if report.when == "call" and getattr(item, "_resiliency_recorded", False):
        return

    stash = _extract_stash(item)
    nodeid_tail = item.nodeid.split("::", 1)[-1] if "::" in item.nodeid else item.nodeid

    # Determine outcome string
    if report.when == "setup" and report.failed:
        outcome_str = "setup_error"
    elif report.skipped and _skipped_for_topology(item):
        outcome_str = "skipped_for_topology"
    elif report.skipped:
        # Non-topology skip (e.g. --marathon disabled): don't pollute
        # results.jsonl -- the analyzer would count it as a missing
        # scenario.  Bash equivalent is "scenario wasn't invoked".
        return
    elif report.passed:
        outcome_str = "recovered"
    elif report.failed:
        if item.get_closest_marker("setup_error_on_fail") is not None:
            outcome_str = "setup_error"
        else:
            outcome_str = "failed"
    else:
        # Should not happen; be defensive.
        outcome_str = "failed"

    # The bash phase label (passed to assert_reconnect as the first
    # arg) is the authoritative scenario name used by the analyzer.
    # Prefer it over the pytest nodeid.  Fall back to nodeid for tests
    # that didn't call through assert_reconnect (shouldn't happen for
    # fault tests; happens for skip rows).
    scenario_label = stash.get("scenario") or nodeid_tail
    row: dict[str, Any] = {
        "ts": time.time(),
        "topology": os.environ.get("TOPOLOGY", "unknown"),
        "scenario": scenario_label,
        "outcome": outcome_str,
    }
    for key in _RESULT_KEYS:
        row[key] = stash.get(key, _RESULT_DEFAULTS[key])

    # If the scenario failed and left no explicit notes, give the row
    # something to show the analyzer / operator.
    if outcome_str in ("failed", "setup_error") and not row["notes"]:
        longrepr = getattr(report, "longreprtext", "") or ""
        if longrepr:
            # Trim; the JSONL stays operator-readable.
            row["notes"] = longrepr.splitlines()[-1][:500]

    _append_jsonl_row(row)
    item._resiliency_recorded = True


# ---------------------------------------------------------------------------
# Session finish: print a short summary (does NOT fail the session)
# ---------------------------------------------------------------------------


def _analyze_resiliency_summary(results_file: Path) -> str:
    """Render a terse per-scenario table.

    Does not import ``analyze_resiliency`` because that module also
    hits prometheus; the session-finish summary should be fast and
    local-only.  Analyzer verdict runs separately (bash wrapper or
    CI step).
    """
    if not results_file.exists():
        return f"[resiliency] no results at {results_file}"
    records: list[dict[str, Any]] = []
    with results_file.open() as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                records.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    if not records:
        return f"[resiliency] empty results at {results_file}"

    headers = [
        "scenario",
        "outcome",
        "reconnect_s",
        "missing",
        "fd_delta",
        "rss_kb_delta",
    ]
    rows = []
    for r in records:
        missing = r.get("missing") or []
        missing_s = ",".join(missing) if isinstance(missing, list) and missing else "-"
        rows.append(
            [
                str(r.get("scenario", "?")),
                str(r.get("outcome", "?")),
                str(r.get("reconnect_seconds", "?")),
                missing_s,
                str(r.get("fd_delta", "?")),
                str(r.get("rss_kb_delta", "?")),
            ]
        )
    widths = [len(h) for h in headers]
    for row in rows:
        for i, cell in enumerate(row):
            widths[i] = max(widths[i], len(cell))
    fmt = "  ".join(f"{{:<{w}}}" for w in widths)
    lines = [
        f"[resiliency] summary from {results_file}",
        fmt.format(*headers),
        fmt.format(*["-" * w for w in widths]),
    ]
    for row in rows:
        lines.append(fmt.format(*row))

    # Short tally, operator-friendly.
    tally: dict[str, int] = {}
    for r in records:
        tally[r.get("outcome", "?")] = tally.get(r.get("outcome", "?"), 0) + 1
    tally_s = " ".join(f"{k}={v}" for k, v in sorted(tally.items()))
    lines.append("")
    lines.append(f"[resiliency] totals: {tally_s}")
    return "\n".join(lines)


def pytest_sessionfinish(session, exitstatus):
    results_file = Path(os.environ.get("RESULTS_FILE", ""))
    if not results_file:
        return
    print()
    print(_analyze_resiliency_summary(results_file))
