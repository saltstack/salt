"""Regression test for the ``workload.sh`` runner-loop target rewrite.

Pins the semantics that keep the function-scoped ``workload`` fixture
from re-introducing the minion-side resource-registry fan-out on
cluster3 after the ``-L`` rewrite on the three ``salt`` CLI loops.

``workload.sh`` runs four concurrent docker-exec loops.  Loops 1-3 call
``salt`` directly and honour ``TARGET_ARGS=(-L $MINION_IDS)`` on
cluster3.  Loop 4 calls ``salt-run --async manage.status``.  The
``manage.status`` runner's public signature defaults
``tgt="*"``/``tgt_type="glob"`` and internally fires
``client.run_job(tgt, "test.ping", ..., tgt_type, ...)`` -- i.e. every
tick of loop 4 publishes ``test.ping`` with ``tgt="*"`` on behalf of
the master even when the rest of the workload is using ``-L``.  On
cluster3 (``dummy_resource_count=200000`` per minion x 5 minions) that
wildcard fans out via ``salt/minion.py::_resolve_resource_targets``
into ``dummy_resource_count × minion_count`` per-resource jobs on
every minion, saturating every per-minion job queue over the course
of the suite and silently starving real ``test.ping`` returns for the
remainder.

CI 47928587378 cluster3-fast surfaced exactly this: 555 WILDCARD_PUBLISH
warnings per master across the 3h job, all ``fun=test.ping
tgt_type=glob tgt='*'``, at the ``RUNNER_INTERVAL=20s`` cadence and
originating in the workload's post-``wait_initial_auth`` runner loop.
See ``agents/reports/cluster3-coordination-residual.md``.

Fix: when ``MINION_IDS`` is set (the cluster3 + any topology the
fixture explicitly targets), pass ``manage.status tgt=<ids>
tgt_type=list`` so the embedded publish takes the same registry-
skipping list branch as the ``-L`` loops.

This test is a script-shape assertion -- it does not run docker.
It launches ``workload.sh`` with env vars that make loop 4 echo its
command to a log file instead of actually docker-exec'ing, then
inspects the recorded invocation.

Lives under ``lib/`` so the resiliency ``pytest.ini`` picks it up.
"""

from __future__ import annotations

import os
import signal
import subprocess
import time
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
WORKLOAD_SH = HERE.parent / "workload.sh"


def _wait_for_line(path: Path, substring: str, timeout: float = 5.0) -> str | None:
    """Poll ``path`` until a line containing ``substring`` appears."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if path.exists():
            with path.open("r", encoding="utf-8") as fh:
                for line in fh:
                    if substring in line:
                        return line
        time.sleep(0.05)
    return None


def _run_workload_capture(
    tmp_path: Path,
    minion_ids: str | None,
) -> tuple[list[str], list[str]]:
    """Launch ``workload.sh`` with a fake ``docker`` shim on PATH that
    logs its argv to ``tmp_path/exec.log``.  Returns
    ``(ping_argv, runner_argv)`` extracted from the shim log.

    Loops fire at ``PING_INTERVAL=1`` / ``RUNNER_INTERVAL=1`` so we can
    stop within a second of capturing one invocation of each loop.  We
    don't need every loop to fire; we just need one runner tick to
    assert its argv.
    """
    shim_dir = tmp_path / "shim"
    shim_dir.mkdir()
    exec_log = tmp_path / "exec.log"
    shim = shim_dir / "docker"
    shim.write_text(
        "#!/usr/bin/env bash\n"
        f'printf "%s\\0" "$@" >> {exec_log}\n'
        'printf "\\n---\\n" >> ' + str(exec_log) + "\n"
        "exit 0\n"
    )
    shim.chmod(0o755)

    env = os.environ.copy()
    env["PATH"] = f"{shim_dir}:" + env.get("PATH", "")
    env["MASTER"] = "c3-salt-master-1"
    env["PING_INTERVAL"] = "1"
    env["GRAINS_INTERVAL"] = "1"
    env["STATE_INTERVAL"] = "1"
    env["RUNNER_INTERVAL"] = "1"
    if minion_ids is not None:
        env["MINION_IDS"] = minion_ids
    else:
        env.pop("MINION_IDS", None)

    workload_log = tmp_path / "workload.log"
    with workload_log.open("w", encoding="utf-8") as fh:
        proc = subprocess.Popen(
            [str(WORKLOAD_SH)],
            stdin=subprocess.DEVNULL,
            stdout=fh,
            stderr=subprocess.STDOUT,
            env=env,
            start_new_session=True,
            cwd=str(HERE.parent),
        )
    pgid = proc.pid

    # Wait up to 5s for the shim to have recorded both a ``salt-run``
    # (loop 4) and a ``salt`` (loop 1) invocation.
    deadline = time.monotonic() + 5.0
    got_runner = False
    got_ping = False
    try:
        while time.monotonic() < deadline:
            if exec_log.exists():
                data = exec_log.read_text(encoding="utf-8")
                got_ping = got_ping or ("\0salt\0" in data)
                got_runner = got_runner or ("\0salt-run\0" in data)
                if got_ping and got_runner:
                    break
            time.sleep(0.1)
    finally:
        try:
            os.killpg(pgid, signal.SIGCONT)
        except ProcessLookupError:
            pass
        try:
            os.killpg(pgid, signal.SIGTERM)
        except ProcessLookupError:
            pass
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(pgid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            proc.wait(timeout=5)

    if not (got_ping and got_runner):
        raise AssertionError(
            f"workload.sh did not emit both loop types within 5s: "
            f"got_ping={got_ping} got_runner={got_runner}; "
            f"exec_log={exec_log.read_text(encoding='utf-8')!r} "
            f"workload_log={workload_log.read_text(encoding='utf-8')!r}"
        )

    # Split ``exec.log`` back into per-invocation argv lists.  Each
    # invocation is ``\0``-separated argv + a trailing ``\n---\n``
    # record marker.
    raw = exec_log.read_text(encoding="utf-8")
    records = [r for r in raw.split("\n---\n") if r.strip()]
    argvs: list[list[str]] = []
    for rec in records:
        parts = [p for p in rec.split("\0") if p]
        argvs.append(parts)

    ping_argv: list[str] = []
    runner_argv: list[str] = []
    # Pick the FIRST ``salt`` and FIRST ``salt-run`` observed.
    for argv in argvs:
        if "salt" in argv and "salt-run" not in argv and not ping_argv:
            ping_argv = argv
        if "salt-run" in argv and not runner_argv:
            runner_argv = argv
        if ping_argv and runner_argv:
            break
    return ping_argv, runner_argv


@pytest.mark.skipif(
    not WORKLOAD_SH.exists(),
    reason=f"workload.sh not at expected path {WORKLOAD_SH}",
)
def test_workload_runner_loop_uses_list_targeting_when_minion_ids_set(tmp_path):
    """With ``MINION_IDS`` set, the runner loop must pass
    ``manage.status tgt=<ids> tgt_type=list`` so the embedded publish
    takes the registry-skipping list branch.

    Before the fix: runner loop used bare ``salt-run --async manage.status``
    which inherits the hard-coded ``tgt="*"`` default and re-introduces
    the per-resource fanout the ``-L`` rewrite on the other loops
    eliminates (CI 47928587378: 555 WILDCARD_PUBLISH warnings per
    master in the cluster3-fast job).
    """
    minion_ids = "scale-minion-1,scale-minion-2,scale-minion-3"
    ping_argv, runner_argv = _run_workload_capture(tmp_path, minion_ids=minion_ids)

    # Loop 1 (the sanity anchor) still uses ``-L <ids>``.
    assert "-L" in ping_argv, f"ping loop lost -L: {ping_argv!r}"
    idx = ping_argv.index("-L")
    assert ping_argv[idx + 1] == minion_ids, ping_argv

    # Loop 4 must pass tgt + tgt_type to manage.status as kwargs.
    assert "salt-run" in runner_argv, runner_argv
    assert "manage.status" in runner_argv, runner_argv
    assert (
        f"tgt={minion_ids}" in runner_argv
    ), f"runner loop missing tgt=<ids> kwarg: {runner_argv!r}"
    assert (
        "tgt_type=list" in runner_argv
    ), f"runner loop missing tgt_type=list kwarg: {runner_argv!r}"
    # And no bare ``*`` leaked into the runner argv.
    assert "*" not in runner_argv, f"wildcard leaked into runner argv: {runner_argv!r}"


@pytest.mark.skipif(
    not WORKLOAD_SH.exists(),
    reason=f"workload.sh not at expected path {WORKLOAD_SH}",
)
def test_workload_runner_loop_keeps_bare_manage_status_without_minion_ids(tmp_path):
    """With ``MINION_IDS`` unset (non-cluster3 topologies), the runner
    loop keeps its legacy bare ``salt-run --async manage.status`` form.

    This is the escape hatch for topologies that do not enable the
    resource registry and for which the wildcard glob is harmless --
    flipping the invocation unconditionally would change the publish
    semantics on single / cluster5 / multimaster where ``tgt='*'`` is
    the documented default and operators may rely on its coverage
    semantics.
    """
    _ping_argv, runner_argv = _run_workload_capture(tmp_path, minion_ids=None)

    assert "salt-run" in runner_argv, runner_argv
    assert "manage.status" in runner_argv, runner_argv
    # No tgt= kwarg -> manage.status takes its default ``tgt="*"``.
    assert not any(a.startswith("tgt=") for a in runner_argv), runner_argv
    assert not any(a.startswith("tgt_type=") for a in runner_argv), runner_argv
