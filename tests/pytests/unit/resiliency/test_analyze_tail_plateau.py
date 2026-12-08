# pylint: disable=resource-leakage
# Standalone analyzer regression tests: write a synthetic JSONL file
# the analyzer reads with ``open()`` (it's a dependency-free script
# and doesn't import ``salt.utils.files``).  Importing fopen() in the
# tests too would layer salt on top of pytest for no benefit; the
# context manager already guarantees close.  Matches
# ``analyze_resiliency.py`` which has the same disable at module top.
"""Regression tests for ``analyze_resiliency``'s tail-plateau guard.

Context: CI run 47928587378 reported ``FAIL: master rss leak: 12136.64
bytes/sec > 10240 (net_delta=28604063 bytes)`` on single-fast.  The
30-min deriv window DID see a real +28 MB step jump, but the step came
from the ``signal_kill_mworker`` + ``signal_kill_publisher`` +
``clock_master_fwd_60s`` cluster at ~22:13-22:14 (fault-forced MWorker
respawn + fleet auth storm) and the series then held perfectly flat
(tail_delta_5m == -73 KB) until the run ended.  The pre-existing
net_delta guard only catches the LR-fit artefact case where the series
ends LOWER than it started; a real step-and-plateau still looks like a
climb across the full window.

Fix: when the deriv exceeds the FAIL threshold AND net_delta is
positive AND the run included one of a small set of known
step-inducing fault scenarios AND the trailing 5m ``delta()`` is under
the equivalent-rate budget, emit WARN instead of FAIL -- the series
has plateaued, not leaked.  Real retention growth keeps climbing past
the fault.

See ``agents/reports/single-fast-master-rss-retention.md``.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[4]
ANALYZE_PATH = REPO_ROOT / "tests" / "resiliency" / "analyze_resiliency.py"


@pytest.fixture(scope="module")
def analyze():
    spec = importlib.util.spec_from_file_location("analyze_resiliency", ANALYZE_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _series(value):
    return {"data": {"result": [{"metric": {}, "value": [0.0, str(value)]}]}}


class FakeProm:
    """Records queries + returns a scripted value per PromQL expression.

    The analyzer calls ``get_slope`` / ``get_net_delta`` /
    ``get_tail_delta`` which internally issue ``deriv()`` or ``delta()``
    over a time range.  Match on prefix (e.g. ``"deriv(..."``,
    ``"delta(..[30m])"``, ``"delta(..[5m])"``) to script each.
    """

    def __init__(self, responses):
        # responses maps promql-prefix -> scalar value
        self._responses = responses
        self.queries = []

    def __call__(self, url, promql):
        self.queries.append(promql)
        for prefix, value in self._responses.items():
            if promql.startswith(prefix):
                return _series(value)
        return {"data": {"result": []}}


def test_tail_delta_shares_backend_with_net_delta(analyze, monkeypatch):
    """``get_tail_delta`` should share ``_query_scalar`` with
    ``get_net_delta`` and therefore honour aggregate=max/min + the
    unreachable-cache fast-path, so the step-and-plateau guard uses
    the same cluster-aware routing as the main gate."""
    prom = analyze.PromState("http://x")
    fake = FakeProm({"delta(salt_master_rss_bytes[5m])": -73000})
    monkeypatch.setattr(analyze, "query_prom", fake)
    assert prom.get_tail_delta("salt_master_rss_bytes", aggregate="max") == -73000.0
    # And the fast-path short-circuit after unreachable:
    prom.unreachable = True
    assert prom.get_tail_delta("salt_master_rss_bytes") == 0.0


def test_step_inducing_scenarios_frozenset_is_stable(analyze):
    """The step-and-plateau guard only trusts the plateau conclusion
    when a known step-inducing fault actually ran.  Freezing the set
    catches accidental widening (which would silence real leaks on
    runs that merely CONTAIN one of these names) and tightening
    (which would re-break the single-fast CI 47928587378 case)."""
    assert analyze.STEP_INDUCING_SCENARIOS == frozenset(
        {
            "signal_kill_mworker",
            "signal_kill_publisher",
            "clock_master_fwd_60s",
            "clock_master_back_3600s",
        }
    )


def test_tail_plateau_tolerance_matches_main_threshold(analyze):
    """The plateau tolerance is 5 min of the FAIL-rate budget.  Any
    runs whose 5m tail is below what the 30m gate would call a leak
    at its own rate PASSes the plateau guard -- any TIGHTER bound and
    the plateau guard would fire on sustained-but-slow leaks it's
    explicitly NOT meant to catch."""
    assert analyze.RSS_TAIL_PLATEAU_BYTES == 5 * 60 * analyze.RSS_LEAK_BYTES_PER_SEC


def _run_main(analyze, monkeypatch, tmp_path, scenarios, prom_responses):
    """Invoke ``analyze_resiliency.main()`` with a synthetic results
    file + scripted Prom.  Returns ``(exit_code, stdout, stderr)``.
    """
    import io
    import json
    import sys

    results = tmp_path / "results.jsonl"
    lines = [
        json.dumps(
            {
                "ts": 1.0 + i,
                "topology": "single",
                "scenario": scenario,
                "outcome": "recovered",
                "reconnect_seconds": 0,
                "attempts": 1,
                "missing": [],
                "fd_delta": 0,
                "rss_kb_delta": 0,
                "fault_seconds": 0,
                "notes": "",
            }
        )
        + "\n"
        for i, scenario in enumerate(scenarios)
    ]
    with open(results, "w", encoding="utf-8") as fh:
        fh.writelines(lines)

    fake = FakeProm(prom_responses)
    monkeypatch.setattr(analyze, "query_prom", fake)

    argv = [
        "analyze_resiliency",
        "--results",
        str(results),
        "--topology",
        "single",
        "--prometheus-url",
        "http://x",
    ]
    monkeypatch.setattr(sys, "argv", argv)
    buf_out = io.StringIO()
    buf_err = io.StringIO()
    monkeypatch.setattr(sys, "stdout", buf_out)
    monkeypatch.setattr(sys, "stderr", buf_err)
    rc = analyze.main()
    return rc, buf_out.getvalue(), buf_err.getvalue()


def test_step_and_plateau_warns_not_fails(analyze, monkeypatch, tmp_path):
    """CI 47928587378 reproduction: 30m deriv flags +12136 B/s with
    +28 MB net delta, but the 5m tail is -73 KB (plateau), AND the
    run includes ``signal_kill_mworker`` -- gate must downgrade to
    WARN."""
    rc, out, err = _run_main(
        analyze,
        monkeypatch,
        tmp_path,
        scenarios=[
            "baseline_idle_short",
            "signal_kill_mworker",
            "signal_kill_publisher",
            "clock_master_fwd_60s",
        ],
        prom_responses={
            "deriv(salt_master_open_fds[30m])": 0.0,
            "deriv(salt_master_rss_bytes[30m])": 12136.64,
            "delta(salt_master_rss_bytes[30m])": 28604063.0,
            "delta(salt_master_rss_bytes[5m])": -73000.0,
        },
    )
    assert rc == 0, (rc, out, err)
    assert "VERDICT: PASS" in out
    assert "WARN: master rss slope" in err
    assert "step-and-plateau artefact" in err
    # The specific scenario names that triggered the step must be
    # named in the WARN so operators can correlate; without them the
    # message would be indistinguishable from the LR-fit artefact
    # case and we'd lose the diagnostic.
    assert "signal_kill_mworker" in err


def test_step_scenario_present_but_tail_still_growing_fails(
    analyze, monkeypatch, tmp_path
):
    """Step-inducing scenario ran AND the series net-grew AND the 5m
    tail is still climbing above the per-second budget: the "plateau"
    half of the guard is NOT satisfied, so FAIL.  Guards against the
    guard itself silencing a real leak that happens to coincide with
    one of these fault tests in the same run."""
    rc, out, err = _run_main(
        analyze,
        monkeypatch,
        tmp_path,
        scenarios=["signal_kill_mworker"],
        prom_responses={
            "deriv(salt_master_open_fds[30m])": 0.0,
            "deriv(salt_master_rss_bytes[30m])": 20000.0,
            "delta(salt_master_rss_bytes[30m])": 30000000.0,
            # tail is still climbing at > 10240 B/s * 5m * 60 budget
            "delta(salt_master_rss_bytes[5m])": 10_000_000.0,
        },
    )
    assert rc == 1, (rc, out, err)
    assert "FAIL: master rss leak" in out
    assert "tail_delta_5m=10000000" in out


def test_no_step_scenario_runs_bypasses_plateau_guard(analyze, monkeypatch, tmp_path):
    """When none of the step-inducing fault scenarios ran, the
    plateau guard MUST NOT apply -- a plateaued-but-net-positive run
    could be a real leak at the tail end of its ramp, and we have no
    other evidence to downgrade.  Here the (hypothetical) plateau is
    irrelevant because no fault forced a step; verdict stays FAIL."""
    rc, out, err = _run_main(
        analyze,
        monkeypatch,
        tmp_path,
        scenarios=["baseline_idle_short", "saltop_mine_burst"],
        prom_responses={
            "deriv(salt_master_open_fds[30m])": 0.0,
            "deriv(salt_master_rss_bytes[30m])": 12136.64,
            "delta(salt_master_rss_bytes[30m])": 28604063.0,
            # Plateaued tail, but no step-inducing scenario ran.
            "delta(salt_master_rss_bytes[5m])": -73000.0,
        },
    )
    assert rc == 1, (rc, out, err)
    assert "FAIL: master rss leak" in out
    # Must NOT consult tail delta since no step scenario ran.
    assert "tail_delta_5m" not in out


def test_negative_net_delta_still_wins_over_plateau_guard(
    analyze, monkeypatch, tmp_path
):
    """Stage ordering: if net_delta <= 0 the LR-fit-artefact WARN
    fires (stage 2) WITHOUT the tail-plateau check (stage 3) needing
    to run -- the end-of-window value is already lower than start,
    so plateau-vs-climb is irrelevant.  Protects the earlier guard
    from being masked by the new one."""
    fake = FakeProm(
        {
            "deriv(salt_master_open_fds[30m])": 0.0,
            "deriv(salt_master_rss_bytes[30m])": 21712.81,
            "delta(salt_master_rss_bytes[30m])": -33_000_000.0,
            # Set a bogus tail_delta: if stage 3 ever fires, this test
            # will catch the mistake because the message changes.
            "delta(salt_master_rss_bytes[5m])": 99_999_999.0,
        }
    )
    monkeypatch.setattr(analyze, "query_prom", fake)

    import io
    import json
    import sys

    results = tmp_path / "results.jsonl"
    with open(results, "w", encoding="utf-8") as fh:
        fh.write(
            json.dumps(
                {
                    "ts": 1.0,
                    "topology": "single",
                    "scenario": "signal_kill_mworker",
                    "outcome": "recovered",
                    "reconnect_seconds": 0,
                    "attempts": 1,
                    "missing": [],
                    "fd_delta": 0,
                    "rss_kb_delta": 0,
                    "fault_seconds": 0,
                    "notes": "",
                }
            )
            + "\n"
        )

    argv = [
        "analyze_resiliency",
        "--results",
        str(results),
        "--topology",
        "single",
        "--prometheus-url",
        "http://x",
    ]
    monkeypatch.setattr(sys, "argv", argv)
    buf_out = io.StringIO()
    buf_err = io.StringIO()
    monkeypatch.setattr(sys, "stdout", buf_out)
    monkeypatch.setattr(sys, "stderr", buf_err)
    rc = analyze.main()
    assert rc == 0, (rc, buf_out.getvalue(), buf_err.getvalue())
    assert "VERDICT: PASS" in buf_out.getvalue()
    # Stage 2 message, not stage 3:
    assert "LR fit biased by" in buf_err.getvalue()
    assert "step-and-plateau artefact" not in buf_err.getvalue()
    # And critically: no 5m tail query was ever issued, because stage
    # 3 never reached.
    assert not any("[5m]" in q for q in fake.queries)
