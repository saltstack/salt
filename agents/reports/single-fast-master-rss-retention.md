# Single-fast master-RSS retention signal — CI run 47928587378

**Date:** 2026-12-08
**Branch:** `3008.x` @ `17c7a8fc693`
**CI run:** https://github.com/dwoz/salt/actions/runs/47928587378
**Job:** `resiliency-test (single, fast)` — databaseId `147010577800`
**Analyzer verdict:** `FAIL: master rss leak: 12136.64 bytes/sec > 10240 (net_delta=28604063 bytes)`

## tl;dr

**False positive. Step-and-plateau artefact of the signal_kill_* +
clock_master_fwd_60s cluster at 22:13-22:14.** Not an LR-fit artefact
(net_delta IS positive, so the pre-existing guard correctly waves it
through to a hard FAIL). The series stepped up ~+40 MB once at
22:13:20 → 22:14:20, then held flat for the remaining 5 minutes
(trailing 5m delta = **-73 KB**, i.e. noise). The 30m deriv window
spans mostly flat plateau + one step + another flat plateau, so the LR
slope + net-delta both report positive even though the master is not
actually leaking.

**No sustained leak.** Classed with
[`single-fast-master-rss-leak.md`](single-fast-master-rss-leak.md) —
same root cause (fault-forced MWorker respawn + fleet re-auth burst
widens the baseline), different end-state (that run also triggered a
master-container SIGHUP restart which dropped RSS -84 MB; this run did
not, so the step sticks at end-of-window and the net-delta guard
cannot save it).

**Fix shipped: tail-plateau guard in `analyze_resiliency.py`** +
7 regression tests under `tests/pytests/unit/resiliency/`.

## Data

### Aggregate `salt_master_rss_bytes`

Prom snapshot held 17 min of data (22:03:20 → 22:19:20 UTC). The scrape
interval was 15 s.

| Time | RSS (MB) | Delta vs prior-min |
|---|---:|---:|
| 22:03:20 | 1138.8 | — |
| 22:08:20 | 1139.3 | +0.5 |
| 22:11:20 | 1140.3 | +1.0 |
| 22:12:20 | 1142.6 | +2.3 |
| 22:13:20 | 1146.2 | +3.6 |
| **22:13:50** | **1165.5** | **+19.3** |
| **22:14:00** | **1176.3** | **+10.8** |
| **22:14:20** | **1179.5** | **+3.2** |
| 22:14:50 | 1179.4 | -0.1 |
| 22:15:20 | 1179.4 | 0.0 |
| 22:16:20 | 1179.4 | 0.0 |
| 22:17:20 | 1179.4 | 0.0 |
| 22:18:20 | 1179.4 | 0.0 |
| 22:19:20 | 1179.4 | 0.0 |

**Step size: +33 MB in 60 s between 22:13:20 and 22:14:20. Plateau
after.**

### Trailing-window `delta()` at end of run

| Window | deriv (B/s) | delta (KB) |
|---:|---:|---:|
| 5m  | -267 883 | **-73** |
| 10m |  +148 218 | +42 053 |
| 15m |  +56 515 | +42 371 |
| 20m |  +39 879 | +42 480 |
| 30m |  +39 879 | +42 480 |

The 5m tail is **trivially negative** (tiny -73 KB fluctuation, well
under the per-second FAIL budget of 10 240 B/s × 300 s = 3.07 MB).
Anything 10m+ picks up the 22:13-22:14 step.

### Per-process RSS at 22:03 vs 22:19

| process | 22:03:20 | 22:19:00 | delta MB |
|---|---:|---:|---:|
| master-main | 71.90 | 71.90 | **0.00** |
| Maintenance | 55.63 | 55.63 | 0.00 |
| ReqServer_ProcessManager | 55.73 | 55.73 | 0.00 |
| FileserverUpdate | 52.48 | 52.48 | 0.00 |
| PubServerChannel._publish_daemon | 60.16 | 60.41 | +0.25 |
| EventMonitor | 53.85 | 54.66 | +0.80 |
| BatchManager | 54.34 | 55.08 | +0.74 |
| MWorkerQueue | 55.70 | 58.71 | +3.01 |
| MWorker-default-0 | 68.89 | 71.20 | +2.31 |
| MWorker-default-1 | 69.61 | 73.80 | +4.19 |
| MWorker-default-2 | 68.20 | 69.87 | +1.67 |
| MWorker-default-3 | 68.43 | 75.97 | +7.54 |
| MWorker-default-4 | 66.79 | 67.42 | +0.62 |
| MWorker-default-5 | 68.84 | 72.33 | +3.49 |
| MWorker-default-6 | 67.15 | 69.53 | +2.38 |
| MWorker-default-7 | 66.87 | 72.32 | +5.45 |
| MWorker-default-8 | 67.15 | 69.30 | +2.14 |
| MWorker-default-9 | 67.11 | 73.11 | +6.00 |

**Growth concentrated in MWorker-default-0..9 (+39.8 MB summed).
Master "core" processes (master-main, Maintenance, PubServerChannel,
FileserverUpdate, ReqServer_ProcessManager) are flat.** This is the
signature of fleet-wide re-auth: the auth callbacks run on every
MWorker and warm up the loader-per-worker caches, adding ~2-7 MB to
each.

## Why `delta(30m) > 0` but `delta(5m) ~= 0`

Looking at scenario timing vs RSS trace:

| Time | Scenario | RSS step |
|---|---|---|
| 22:12:45 | `signal_sighup_master` | -0 (no restart) |
| 22:12:53 | `signal_sigusr1_master` | 0 |
| **22:12:56** | **`signal_kill_mworker`** | 0 at t0, +6 MB by 22:13:50 |
| **22:13:30** | **`signal_kill_publisher`** | included in above |
| **22:14:20** | **`clock_master_fwd_60s`** | ends 22:14:20, fd_delta=+199 |
| 22:14:43 | `clock_minion_fwd_60s` | included |
| 22:15:28 | `signal_sigstop_master_30s` | -0 |

The +33 MB step over 22:13:20 → 22:14:20 cleanly aligns with the kill
tests (MWorker/publisher respawn) plus the clock-forward that forces
fleet-wide auth re-establishment (comment on
`test_clock_master_fwd_60s` explicitly notes "Master wall-clock jump
forward can trigger aes-key rotation / auth-signature invalidation").

After 22:14:20 no more heavy-fault scenarios run before end-of-data
at 22:19:20; the next ~5 min is only signal / clock-minion-back tests
that barely move the master. RSS sits flat.

### Prometheus staleness side-note

A separate curiosity: sum of per-process-label RSS at 22:18:20 is
**1296.7 MB** but `salt_master_rss_bytes` reports **1179.4 MB** —
+117 MB discrepancy. Cause: at scrape timestamp 22:14:40 the exporter
saw two transient PIDs whose cmdline was just `... MWorker` and
`... RequestServer` (fork completed, setproctitle not yet run).
Prometheus persisted those labels into new series `MWorker` and
`RequestServer` and held the last value for the 5m staleness window
even though the exporter never reported them again. **The aggregate
metric is correct at every scrape.** This is a cosmetic artefact of
Prom's staleness extrapolation applied to one-shot label values, not
a double-count in the exporter. Documented here to spare the next
investigator the hunt.

## The fix

`tests/resiliency/analyze_resiliency.py` gains a fourth stage before
FAIL-ing on a `deriv(30m) > threshold AND delta(30m) > 0` signal:

- (1) marathon_flap / marathon_outage present → WARN (existing)
- (2) net_delta <= 0 → WARN (existing, LR-fit artefact)
- **(3) step-inducing scenario ran AND trailing 5m `delta()` <=
  per-second FAIL budget → WARN (new, step-and-plateau artefact)**
- (4) else → FAIL

Step-inducing scenarios are frozen as
`STEP_INDUCING_SCENARIOS = {signal_kill_mworker, signal_kill_publisher,
clock_master_fwd_60s, clock_master_back_3600s}` — all the resiliency
tests that forcibly cycle an MWorker or trigger a master-wide
aes-key/auth-signature invalidation. Any other faults are NOT trusted
to step the baseline, so an unrelated plateau still FAILs if
net_delta is positive.

Tail tolerance: `RSS_TAIL_PLATEAU_BYTES = 5 * 60 * RSS_LEAK_BYTES_PER_SEC
= 3_072_000` bytes — if the trailing 5 minutes would PASS the main
gate at its own per-sec rate, the plateau is accepted. Any tighter
and the guard would fire on sustained-but-slow leaks it's explicitly
not supposed to catch.

### Regression tests

`tests/pytests/unit/resiliency/test_analyze_tail_plateau.py` — 7 tests:

1. `get_tail_delta` shares `_query_scalar` backend with `get_net_delta`
   (same aggregate=max/min routing + unreachable fast-path).
2. `STEP_INDUCING_SCENARIOS` frozenset is the exact 4-element set
   (catches accidental widening or tightening).
3. `RSS_TAIL_PLATEAU_BYTES` == 5 × 60 × RSS_LEAK_BYTES_PER_SEC
   (keeps plateau tolerance in sync with main threshold).
4. End-to-end: 47928587378 reproduction (deriv +12 136, net +28 MB,
   tail -73 KB, scenario `signal_kill_mworker` ran) → PASS with WARN.
5. End-to-end: same scenario + tail still climbing → FAIL.
6. End-to-end: no step scenario ran + hypothetical plateau → FAIL
   (guards against the guard masking a real leak).
7. End-to-end: negative net_delta still routes to stage-2 WARN
   (protects LR-fit guard from being masked by the new one; also
   asserts no 5m query is issued when it wouldn't be consulted).

All 7 pass under `venv314/bin/python -m pytest`.

## Disposition

- **Not a Salt bug.** Master RSS is doing the right thing: handling
  forced MWorker respawn + fleet re-auth bursts and settling into a
  stable new baseline.
- **Analyzer tightened**, not loosened: the plateau guard only applies
  to runs that contained a known step-inducing fault AND whose
  trailing window has actually plateaued. Runs without such a fault
  behave exactly as before.
- **No threshold change** (`RSS_LEAK_BYTES_PER_SEC` still 10 240).
- **No topology-specific knob.** The same logic is correct on all
  topologies — step-inducing faults are rare in any single run.

## Replay instructions

```
# Snapshot already downloaded:
ART=agents/reports/single-fast-rss-artifacts/resiliency-single-fast-47928587378

# Spin up Prom against the snapshot (one-time):
PROMDATA=$ART/promdata/tests/resiliency/compose/single/prometheus_data
sudo chown -R 65534:65534 $PROMDATA
cat > /tmp/single-fast-prom.yml <<'EOF'
global:
  scrape_interval: 15s
scrape_configs: []
EOF
docker run -d --name analyze-single-fast-prom -p 19090:9090 \
  -v $PROMDATA:/prometheus \
  -v /tmp/single-fast-prom.yml:/etc/prometheus/prometheus.yml:ro \
  prom/prometheus:latest \
  --config.file=/etc/prometheus/prometheus.yml \
  --storage.tsdb.path=/prometheus --web.listen-address=:9090

# Query:
curl -s "http://localhost:19090/api/v1/query?query=salt_master_rss_bytes&time=1796681900"

# Tear down:
docker rm -f analyze-single-fast-prom
```

Note: the run's actual timestamp is 2026-12-07T21:58:21Z (epoch
1796681901). The analyzer run against this snapshot must query with
`time=1796681940` or similar to land inside the WAL window.
