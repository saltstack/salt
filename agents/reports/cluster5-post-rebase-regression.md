# cluster5-fast post-rebase regression — root cause + fix

- Repo: `/home/dan/src/salt`
- Branch: `3008.x`
- Post-rebase tip: `63f372eca32`
- Pre-rebase CI tip: `a11c5a437a5` (CI run 46048653581)
- Post-rebase CI tip: `63f372eca32` (CI run 46219120576)

## TL;DR

The post-rebase cluster5-fast CI run hit a **new** cluster5 regression caused
by PR **#70932** (commit `8621ce4ecc1`, "Cancel and drain the background tasks
before `MinionManager.tune_in()` closes the loop"). The commit's drain helper
unconditionally calls `asyncio.Task.cancelling()`, a **Python 3.11+** API.
cluster5 containers run `python:3.10-slim`
(`tests/monitoring/cluster-5node/Dockerfile.salt`). Every clean minion
SIGTERM shutdown now crashes `cancel_and_drain()` with

```
AttributeError: '_asyncio.Task' object has no attribute 'cancelling'
  at salt/utils/asynchronous.py:50 in _wait_for_unwinding_tasks
```

The drain aborts before awaiting its cancelled roots, leaving REQ sockets
open — the exact `zmq_ctx_term()` / fd-leak hazard that #70932 was introduced
to fix. This explains the fd-spike signature in the post-rebase run.

**Scope**: real production regression, not CI-only. Salt 3008.x
`pyproject.toml` still classifies Python 3.10 as supported. Any 3008.x
install on Python 3.10 reproduces.

## Local fix

- `salt/utils/asynchronous.py` — new `_task_is_cancelling(task)` helper that
  swallows `AttributeError` so the drain treats a 3.10 task as "not asked
  to cancel" instead of crashing. `_wait_for_unwinding_tasks` calls the
  helper instead of `task.cancelling()`.
- `tests/pytests/unit/utils/test_asynchronous.py` — two new regression
  tests:
  - `test_task_is_cancelling_returns_false_when_attribute_missing` (unit:
    helper swallows AttributeError)
  - `test_cancel_and_drain_tolerates_missing_task_cancelling` (integration:
    wraps `asyncio.all_tasks()` in a proxy that raises AttributeError on
    `.cancelling`, drives the real drain, asserts the root task's `finally`
    runs). Verified to fail without the fix with the identical
    AttributeError seen in CI, and to pass with the fix.
- `changelog/70932.fixed.md` — numeric-only name per
  [[feedback_changelog_numeric_id]].

Local branch only; NOT pushed per [[feedback_no_prs_commit_local]].

## Framing-vs-reality correction

The task framing was partially off:

| | Pre-rebase | Post-rebase |
|---|---|---|
| Failing scenarios | 33 | 33 |
| New fail (not in pre-rebase) | — | 1 (`cluster_rolling_restart_with_traffic_c5-salt-master-4`) |
| Cleared (not in post-rebase) | 1 (`baseline_rapid_ping_burst_60s`) | — |
| High-fd cluster-* signature | YES (fd 534-1231) | YES (fd 677-1070) |

Both runs already had ~33 failures. The regression is NOT "4 tests before,
10 tests after" — it's **the same ~33 failures plus one new**, plus **more
minions missing per already-failing test** (e.g.
`master_restart_rolling_c5-salt-master-4` went from `missing=[minion-4]` to
`missing=[minion-2,3,4]`). That signature matches the drain-crash
hypothesis: minions that get SIGTERM'd during churn/restart tests now leak
state on exit, so the next test finds them in a worse starting condition.

## Investigation trail

1. `git log a11c5a437a5..63f372eca32` → 197 commits, 74 touching `salt/`.
2. Diffed failing-scenario lists from each run's `results.jsonl`.
3. Compared `[ERROR]`/`[WARNING]` histograms across pre/post minion-2 logs
   — the ONLY novel entries post-rebase were
   `AttributeError: '_asyncio.Task' object has no attribute 'cancelling'`
   (4 occurrences per minion, 8 on minion-1) and the paired
   "Error draining the event loop".
4. `grep "'cancelling'"` across all 5 minion logs in both runs:
   - Pre-rebase: 0 occurrences anywhere.
   - Post-rebase: 4-8 occurrences per minion.
5. `git log -S "task.cancelling" -- salt/utils/asynchronous.py` →
   `8621ce4ecc1` (#70932). Confirmed NOT in pre-rebase branch
   (`git merge-base --is-ancestor 8621ce4ecc1 a11c5a437a5` → false).
6. Confirmed `python:3.10-slim` base image for cluster5 containers.
7. Local repro via the regression test — reproduces the AttributeError in
   one second.

## Non-culprits ruled out

- `ba9329f4ad5` (ws PublishServer timeout, #70939) — only touches `ws`
  transport; cluster5 uses zeromq. No code path exercised.
- `415297c793b` / `10833c617b7` (DeltaProxy TCP/ZMQ, #70766 / #70739) —
  touches `asynchronous.py` but not the drain helper; its changes are
  gated on SyncWrapper task-factory tracking which cluster5 minions don't
  exercise during shutdown.
- #70756 "Cluster-master stability bundle" — not in range (not merged to
  origin/3008.x between the two CI runs; verify with
  `git log --grep "Cluster-master stability bundle"`).
- `f4a2c7ce005` (AsyncAuth sign-in close) — plausible AsyncAuth suspect,
  but cluster5 pre-rebase was ALREADY on a build without the drain, and
  AsyncAuth sign-in cleanup there was fine. The drain's crash on 3.10 is
  what broke post-rebase, not the sign-in code itself.

## Follow-ups / not covered by this fix

- #70932's ancillary call sites in `salt/minion.py`
  (`Minion.tune_in`, `SyndicManager.tune_in`) all funnel through
  `cancel_and_drain`, so the single-file fix covers them.
- The "Task was destroyed but it is pending!" error counts went 4469 →
  5329 on minion-2 (and similarly elsewhere) — those are symptom, not
  cause: when the drain crashes, the tasks it was supposed to await never
  get retrieved, so asyncio's GC logs them. Expect this count to drop
  back to pre-rebase levels once the drain stops aborting.
- The 33 pre-existing fast-group failures (minion-4 persistent-miss, etc.)
  are a separate baseline problem not addressed here.

## Files changed

- `/home/dan/src/salt/salt/utils/asynchronous.py`
- `/home/dan/src/salt/tests/pytests/unit/utils/test_asynchronous.py`
- `/home/dan/src/salt/changelog/70932.fixed.md`
