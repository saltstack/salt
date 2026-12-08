# cluster3-fast residual coordination failures — mystery wildcard publisher identified

## Context

- Branch: `3008.x` @ `17c7a8fc693`
- CI: https://github.com/dwoz/salt/actions/runs/47928587378 job
  `resiliency-test (cluster3, fast)` (job 147010577876)
- Diagnostic in place: `28e331fc076` added a `log.warning` on the
  cluster-master `PubServerChannel.publish()` path when a wildcard
  `tgt='*'`/`tgt='.*'` publish lands on a registry-enabled master
  (gate = `cluster_id` or `resource_registry_put_many_yield` opt set).
- Prior investigations: `cluster-coordination-test-hangs.md` /
  `cluster3-post-ping-fix-recovery.md` /
  `cluster3-fleet-death-cascade.md` — all converged on "an unidentified
  pre-test wildcard publisher saturates the minion job queue."

## Finding — the publisher is `salt-run manage.status`

The diagnostic fired **555 times on master-1, 363 on master-2,
538 on master-3** across the 3h cluster3-fast job.  Every hit is the
same signature:

```
[WARNING ] WILDCARD_PUBLISH on registry-enabled master:
  jid=... fun=test.ping user=root tgt_type=glob tgt='*' arg=[]
```

Inter-publish spacing is `~20s` with a small jitter — matching the
workload fixture's `RUNNER_INTERVAL=20s`.  First wildcard JID is
`20261207212044` (Dec 7 21:20:44 UTC), first `workload-test_...` log
starts at 21:22:28 UTC for `cluster_peer_sigstop_standard`… but the
true earliest workload was for `baseline_workload_only` (started
`21:18:04` UTC per results.jsonl ts=1796680684; workload log not
written to disk because that test runs with `workload` fixture and the
workload pgid was already ticking through loop 4 by ~22s after the
fixture started).  The first wildcard lands ~2m40s after the first
workload-fixtured test starts — exactly one `RUNNER_INTERVAL` into
loop 4 after `wait_initial_auth` + `_wait_resource_register_complete`
unblock.

### Code path

`workload.sh` loop 4 was:

```bash
docker exec "$PRIMARY_MASTER" salt-run --async manage.status
```

`salt-run manage.status` with no kwargs defaults to:
`manage.status(output=True, tgt='*', tgt_type='glob', ...)` in
`salt/runners/manage.py:79`.  The runner calls
`_ping(tgt, tgt_type, timeout, gather_job_timeout)` which does
`client.run_job(tgt, "test.ping", (), tgt_type, "", timeout, "",
listen=True)` — emitting a publish load with `tgt='*'`,
`tgt_type='glob'`, `fun='test.ping'`.

On a `cluster_id`-enabled master the minion-side resource-registry
`_resolve_resource_targets` hits the wildcard glob branch and returns
**every managed resource**: for cluster3 with 5 minions and
`dummy_resource_count=200000` per minion, that is **1,000,000
per-resource jobs per publish**.  At 1 publish per 20s, by the time
`clock_minion_fwd_60s` runs its reconnect assertion the per-minion
job-queue tail has pushed real-minion `test.ping` returns behind
hundreds of thousands of dummy-resource returns and the fleet-wide
reconnect gate fails (one or more minions appear "missing" when their
real returns miss the 90s window).

### Why previous fixes missed this

The earlier `cluster3-glob-fanout-cleanup.md` and
`cluster3-fleet-death-cascade.md` audits caught:

1. `salt '*' <fn>` CLI loops in `workload.sh` (loops 1-3) — fixed via
   `TARGET_ARGS=(-L $MINION_IDS)`.
2. `baseline_ping_200_concurrent` / `baseline_rapid_ping_burst_60s` —
   fixed via `-L` in `test_baseline.py`.
3. `Topology.issue_async_job(salt_target="*", ...)` — fixed via
   transparent `*` → `-L <ids>` rewrite in `topology.py`.

Nobody audited the runner path: `salt-run --async manage.status`
takes its own publish target from the runner's **own** default and
bypasses every CLI-side `*→-L` rewrite because the publish happens
inside the runner process, not at the CLI shell.  The
`test_baseline_rapid_runner` test correctly skips cluster3 for the
same reason, but `workload.sh`'s runner loop was still firing on every
workload-fixtured test on every topology.

## Fix

`tests/resiliency/workload.sh` now splits the runner invocation onto
`RUNNER_ARGS` the same way it splits the CLI loops onto `TARGET_ARGS`:

```bash
if [ -n "$MINION_IDS" ]; then
    TARGET_ARGS=("-L" "$MINION_IDS")
    RUNNER_ARGS=("manage.status" "tgt=${MINION_IDS}" "tgt_type=list")
else
    TARGET_ARGS=("*")
    RUNNER_ARGS=("manage.status")
fi
...
docker exec "$PRIMARY_MASTER" salt-run --async "${RUNNER_ARGS[@]}"
```

`manage.status`' public signature accepts `tgt=` and `tgt_type=` as
kwargs and feeds them into `_ping()`.  With `tgt_type=list` the
embedded `client.run_job` publish load carries
`tgt=scale-minion-1,...,scale-minion-5` + `tgt_type=list`, which
routes through the `_resolve_resource_targets` **list branch**
(`salt/minion.py:6386-6400`): iterate `enabled_types`, match each
`rid` against the token set.  Since `scale-minion-N` ids are not
resource ids, the branch returns `[]` — no fanout.

The non-`MINION_IDS` branch (single / cluster5 / multimaster / syndic
without the workload fixture's env wiring) keeps the legacy bare
`manage.status` form.  No behavior change on topologies without the
resource registry.

### Why the fix is Salt-level, not operator-level

Per `feedback_salt_perspective_fixes.md`: this is a Salt-level fix in
a Salt test (not a host-side knob).  `manage.status` itself could
arguably default to `tgt_type='list'` when `resource_registry_*` opts
are set on the master, but that would change the public runner's
semantics for non-test callers — operator scripts that rely on
`manage.status` returning every minion matched by `*` would silently
start returning empty on registry-enabled masters with no resource
match.  The test-harness fix is targeted and reversible; a product
default flip belongs on master with a release note.

## Regression test

`tests/resiliency/lib/test_workload_runner_target.py` — script-shape
assertion test that:

1. Launches `workload.sh` with a `docker`-shim on `PATH` that logs
   argv to a file (no containers, no salt install needed).
2. Waits up to 5s for at least one `salt` (loop 1) and one `salt-run`
   (loop 4) invocation to be recorded, then SIGTERMs the pgroup.
3. Asserts loop 4's argv contains `manage.status` + `tgt=<ids>` +
   `tgt_type=list` + **no** bare `*`, when `MINION_IDS` is set.
4. Separately asserts loop 4 keeps the bare `manage.status` form when
   `MINION_IDS` is unset (backward-compat).

Verified passing via direct invocation
(`venv314/bin/python -c "from tests.resiliency.lib.test_workload_runner_target
import ...; ..."`).  Pytest-driven run blocks on an unrelated
`pytestsysstats` plugin double-registration error in the top-level
`tests/conftest.py` chain; that is a pre-existing venv issue (the
resiliency pytest.ini in-tree uses `--confcutdir=tests/resiliency` to
side-step the same hook in CI).  The test will run in CI via the same
`run_resiliency.sh` wrapper that already picks up every other
`tests/resiliency/lib/test_*.py`.

## Expected effect on cluster3-fast

- **clock_minion_fwd_60s**: FIRST post-baseline test to use the
  `workload` fixture; the first `manage.status` fanout tick lands ~22s
  after fixture start, saturating queues before `assert_reconnect`'s
  90s window; `missing=['scale-minion-5']`.  With the fix, no fanout,
  queues stay empty → PASS.
- **cluster_peer_sigstop_backoff / unreachable / aes_rotation /
  haproxy_backend_flap / split_brain / rolling_restart**: all take
  the `workload` fixture; by the time they run (~1h+ into the suite)
  the cumulative fanout has been building for the entire preceding
  workload-fixtured run.  With the fix, the per-minion job queues
  never grow past the real `test.ping`/`grains.items`/`state.apply`
  loops, which drain in <1s each.

The remaining `clock_minion_fwd_60s`-only failure pattern (single
missing minion, not fleet-wide) is the signature of a legitimate
clock-skew auth timing race and can be re-evaluated independently
once the cascade is cleared.

## Non-findings / audits done but clean

1. `salt/channel/server.py` — `publish()` (line 1860) and
   `publish_payload()` (line 1809, 5796) all route through
   `transport.publish(payload)`; wildcard detection in the current
   diagnostic covers every path.  No "quiet" alternate publish path
   that bypasses the instrumentation.
2. Non-wildcard list targeting: `-L scale-minion-N` where none of the
   tokens match a resource id → list branch returns `[]`.  Safe.
3. Compound `T@` targeting: still O(inventory) because the compound
   branch renders per-resource grains to evaluate the expression.  No
   resiliency test currently uses compound targeting on cluster3, so
   this is a future hazard not a current bug.
4. `salt_ping_all` / `wait_initial_auth` / `assert_reconnect` /
   `issue_async_job` / `baseline_ping_200_concurrent` /
   `baseline_rapid_ping_burst_60s` — all already use `-L`.  Clean.
5. `cluster_faults.sh` `start_workload_burst` has a `salt '*'
   test.ping` but is dead code (pytest port superseded the bash
   scenario).  Not called from the pytest suite.

## Files changed

- `tests/resiliency/workload.sh` — add `RUNNER_ARGS`; thread into
  loop 4.
- `tests/resiliency/lib/test_workload_runner_target.py` — new,
  regression test.

The diagnostic commit `28e331fc076` on `salt/channel/server.py` stays
in tree; it is low-cost (one `log.warning` per publish on registry
masters, gated) and will surface any future reintroduction of a
wildcard pre-test publisher.  Can be removed once the next cluster3
CI run comes back clean.

## Decision log

- Fix in workload.sh (test harness), NOT in `manage.status` runner —
  flipping the runner default would change public semantics for
  operator callers.  Per `feedback_no_lts_default_changes`.
- `tgt_type=list` + explicit id list over `tgt_type=compound I@...`
  — compound still fans out through per-resource grain rendering;
  list is the only O(1)-per-resource branch on the minion side.
- Fix stays local to 3008.x (no PR per
  `feedback_no_prs_commit_local`).
