# mm-failover / mm-hothot `fd_delta=0 rss_delta_kb=0` hang — diagnosis

Branch: `3008.x` @ `63f372eca32` (post-rebase, PR #70772 + follow-ups landed).
CI: https://github.com/dwoz/salt/actions/runs/46219120576

## TL;DR

The symptom is **not** PR #70772's `_authenticate_future` double-set race, and the
follow-ups (`f4a2c7ce005`, `fef6ab7342e`, `a1b48e2d24a`, `d64c267cbdd`) do not
regress or re-open it. The hang signature `missing=['mm-minion-1'], attempts=6,
fd_delta=0, rss_delta_kb=0` appears on a deterministic pattern of tests that
have in common **one interruption to minion⇄master connectivity that lasts at
least `PHASE_DURATION_SEC` (90 s)**, followed by a `RECOVER_STANDARD_SEC` (180 s)
probe window. The failing tests are the subset where the minion has to
re-auth or re-resolve master IPs from scratch, and the probe gives up before
the reconnect completes.

Pattern evidence is in `agents/scratch/mm-fd0-logs/` (both this run and the
prior CI run 46048653581).

## What I looked at

1. `salt/crypt.py` — the full `AsyncAuth.authenticate()` /
   `_on_sign_in_done` / `_on_waiter_done` / `_sign_in_task` lifecycle (lines
   1241–1502). Behavior under the lifecycle in the ticket description:
   - Minion connected, `_last_result=(True,)` → `authenticated` is True
     → `channel/client.py:270` skip; no `authenticate()` call.
   - TCP RST / keepalive on the long-running req channel raises
     `SaltReqTimeoutError` → `salt/transport/zeromq.py:2647` logs
     `[ERROR] Request timed out while waiting for a response. reconnecting.`
     and calls `self._reconnect()` on the transport, not `auth.authenticate()`.
   - The `status.master` schedule (15 s interval) checks
     `remote_port_tcp(port)` not auth state; fires `__master_disconnected`
     when the kernel drops the TCP tuple, which routes via
     `salt/minion.py:5394` to `eval_master(failed=True)` → fresh
     `AsyncPubChannel` → fresh `AsyncAuth` instance keyed on new
     `(master, io_loop)` tuple.
   This path has **no caller of `authenticate()` that would hit the fixed
   double-set race**; the race required two concurrent waiters on a single
   `_authenticate_future`. The 3008.x tree correctly spawns a fresh sign-in
   task per `eval_master` call (new master key + new io_loop binding).

2. `salt/minion.py::MinionManager` (multi-master): I confirmed that in
   `master_type: failover`, the MinionManager spawns a SINGLE `Minion` (not
   one per master) that iterates `opts["local_masters"]` inside
   `eval_master`. Each failover candidate gets its own `AsyncAuth` via
   `AsyncPubChannel.factory`, so the `__singleton_init__` key (master-uri,
   io_loop) fans out correctly. `invalidate()` on the OLD channel runs
   before `connect_master` re-enters `eval_master`
   (`salt/minion.py:2454`). No shared state from the previous
   `AsyncAuth` leaks into the next failover attempt.

3. Follow-up commits: verified present in tree
   (`git log --oneline origin/3008.x | grep -iE 'crypt|sign_in'` lists
   `e9a25963bc7` (#70772) and `f4a2c7ce005` (#70859); `a1b48e2d24a` and
   `d64c267cbdd` are the quick follow-ups also present).

4. Failing CI log for `mm-failover-fast` (job 141209731603) pulled via
   `gh run download`. **Logs are heavily truncated**: docker-compose uses
   `json-file` driver with `max-size: 20m, max-file: 3` (60 MB total per
   container), and the `heavy.cmd` state runs `ps aux; ls -R /etc` in a
   50-batch loop during workload, blowing the ring buffer. The first
   `[INFO]`-level salt log line in `mm-salt-minion-1.decoded.log` is at
   **02:46:03 UTC**, but the first failing test ran at **02:28:58** (17
   minutes earlier); the minion's view of that window is **gone**. The
   master-a log is restart-log-only for the entire 02:28–03:10 window; the
   master-b log only starts logging publishes at 03:10:05. So any
   observational claim like "no auth attempt logged" is inconclusive
   because the relevant lines are **rotated out**, not absent.

5. Timeline of failing scenarios across two runs is **identical**:
   - mm-failover-fast CI 46219120576 and 46048653581 both fail the same
     first three tests after bringup (`multimaster_primary_unreachable`,
     `multimaster_both_masters_restart_staggered`, `disk_cache_enospc`)
     then recover 4 tests, then fail the four `orch_*` tests.
   - mm-hothot-fast fails only the three minion-side orch_* tests
     (`disconnect_minion`, `volume_remount_simulate`,
     `restart_docker_bridge_iface_down`) and `network_partition_full`
     — the subset where the MINION loses network vs. just a master.
   - single-fast fails ONLY `orch_docker_network_disconnect` (master
     disconnect on a single-master topology — no failover available).
   - syndic-fast fails none.
   - The determinism rules out #70772's race.

## Root cause assessment

`fd_delta=0 rss_kb_delta=0` is **not** the same as "both samples returned
0, 0". `delta = after - before`, so the signature means
`after.fds == before.fds AND after.rss_kb == before.rss_kb` — not that
either is zero.

On the failure path (`tests/resiliency/lib/topology.py:1439`) the
`after` sample is taken inline WITHOUT the 2-second `SAMPLE_SETTLE_SEC`
pause and WITHOUT pausing the workload fixture. A healthy running
minion with a workload loop hammering it with test.ping / grains /
state should show NON-ZERO fd / rss drift across a 180 s window. Zero
drift in that window means **the minion is not making progress** —
asyncio loop blocked, no process forks for scheduled jobs, no
module-reload RSS churn, no auth attempts opening sockets.

This IS consistent with a wedge, not just a slow retry. BUT: the
same minion recovers for later tests within the same CI run, so the
wedge is transient. Candidates for what's holding the loop:

- A long `asyncio.sleep` inside `AsyncAuth._authenticate` — default
  `acceptance_wait_time=10` doubling to `acceptance_wait_time_max=60`
  per retry (`salt/crypt.py:1576-1585`). During a stretch of failed
  sign-ins, the loop IS running but spends >95% of wallclock in
  `asyncio.sleep(60)` and makes no visible progress (no socket, no
  state).
- The outer `eval_master` retry loop also sleeps `acceptance_wait_time`
  between full passes (`salt/minion.py:1371`).
- Under `master_tries: -1` the minion will stay in this loop forever.
- The minion log we DID capture (lines 2775260–2775301 of the decoded
  log) shows exactly this pattern on a LATE reconnect:
  ```
  [INFO] Master ip address changed from 10.88.0.4 to 127.0.0.1
  [ERROR] Request timed out while waiting for a response. reconnecting.
  [INFO] Master mm-salt-master-a could not be reached, trying next master
  ... (9× alternating a / b, ~20 s per pair)
  [INFO] Master ip address changed from 127.0.0.1 to 10.88.0.12
  [INFO] Re-initialising subsystems for new master mm-salt-master-b
  [INFO] Minion is ready to receive requests!
  ```
  That whole sequence takes roughly 3 minutes end-to-end. Under the
  test's 180 s `RECOVER_STANDARD_SEC` cap, probes 1 through 5 miss and
  the test records `failed`. A 6th attempt is close to the deadline but
  the minion is still bouncing between the dead master-a cache and the
  newly-resolved master-b at `127.0.0.1` (a DNS resolver artifact
  during docker network reconnect) before it finally lands on
  `10.88.0.12`.

The `127.0.0.1` observation deserves a note:

> `Master ip address changed from 10.88.0.4 to 127.0.0.1`

is `resolve_dns(opts)` returning 127.0.0.1 for `mm-salt-master-a` AND
`mm-salt-master-b`. That's the docker-internal DNS answering `::1` /
`127.0.0.1` during the race window where a container is being
re-attached to the network. The minion dutifully records it as an IP
change, tries to connect to `127.0.0.1:44506`, gets `SaltReqTimeoutError`
through the retry wait, and bounces. This is a test infra observation,
not a salt bug — but it compounds the per-cycle cost.

## Why the mm-failover first-test-batch fails and the hothot version (mostly) doesn't

mm-failover's `minion-failover.conf` sets `master_type: failover` with
`master_shuffle: True`. The minion connects to ONE master at a time
(random pick). mm-hothot uses `master_type: str` (all-hot), the minion
connects to both masters simultaneously.

Consequence: on mm-failover, `multimaster_primary_unreachable`
disconnects master-a. If the minion's initial shuffle picked master-a,
it must fail over to master-b. The failover path under the current
code:

1. `status.master` scheduled every 15 s → eventually fires
   `__master_disconnected` once the kernel sees the TCP tuple drop.
2. Minion event handler at `salt/minion.py:5345-5470` closes the pub
   channel, calls `eval_master(failed=True)`, which cycles through
   `local_masters` sleeping `acceptance_wait_time` between each.
3. Each candidate master gets a fresh `AsyncPubChannel.factory` + new
   `AsyncAuth` instance keyed on its URI (per `_auth_singleton_key` at
   `salt/crypt.py:1057-1067`).
4. Sign-in to master-b succeeds, `_post_master_init` runs, `Minion is
   ready to receive requests!` is logged.

On mm-hothot, step 1 never happens because master-b is already connected.
This matches the observation that mm-hothot passes the primary_unreachable
variant (`one_master_tc_partition`) that mm-failover fails on
(`multimaster_primary_unreachable`).

## Is this a #70772 regression?

**No.** Evidence:

1. The failure signature is identical across the pre-rebase run
   (46048653581) and the post-rebase run (46219120576). PR #70772 was
   already present in the pre-rebase branch as `e9a25963bc7` (confirmed
   in `git log origin/3008.x`); the rebase added the three
   follow-ups which only tighten cancellation teardown, not the
   `_last_result` path. If the follow-ups had introduced a regression we
   would see a difference between the two runs; we do not.
2. The description of "ESTABLISHED sockets to the master but a dead
   coroutine" from PR #70772 IS consistent with what we observe, but
   the ESTABLISHED-socket symptom here is a *consequence* of
   `docker network disconnect` leaving the kernel-side TCP state
   intact (no FIN/RST exchange), not a coroutine wedge. The minion
   eventually notices via `master_alive_interval=15s` +
   `status.master`'s `remote_port_tcp` check (once the kernel drops the
   TCP tuple after ~2 min of keepalive silence) and recovers, but
   that recovery exceeds the 180 s probe budget.
3. The `syndic-fast` topology (same minion code, same crypt path, no
   failover) passes. If #70772's race were the cause, we would see
   hangs on the syndic path too under the matching fault.

## Is there a Salt-level fix in reach?

Three candidates, in order of reach for a 90-minute budget:

### (A) Shorten the TCP keepalive on the minion req channel [infra,
not code]

The test's `minion-failover.conf` is missing explicit zmq keepalive
tuning. Default `tcp_keepalive_idle=300` means the kernel waits 5 min
before sending the first keepalive probe — long after the 180 s probe
window. Dropping to `tcp_keepalive_idle: 30` would cut the detection
latency and let `master_alive_interval=15` actually see dead sockets on
time.

This is a **test config change**, not a Salt bug. It might belong in
`tests/resiliency/compose/multimaster/minion-failover.conf`.

### (B) Make `status.master` notice "my ESTABLISHED socket is probably
dead" sooner

`remote_port_tcp(port)` lists kernel-visible connections. Under docker
network disconnect, the kernel's TCP tuple for the minion→master
connection can stay in ESTABLISHED state for the keepalive window
(default 2h, test-tuned via `net.ipv4.tcp_keepalive_time`). During that
window `status.master` returns True and no failover is triggered.

A fix would be to **supplement the kernel-tuple check with a
liveness ping** — e.g. a short-timeout `req_channel.send({"cmd":
"_minion_event", "ping": true})` and treat a `SaltReqTimeoutError` as
"disconnected" for scheduling purposes. This is a non-trivial behavior
change on an LTS branch and should NOT be flipped by default
(cf. `[[feedback_no_lts_default_changes]]`). Candidate for master-only
with an opt-in knob on 3008.x.

### (C) Nothing — this is working as designed

If the user story is "docker network disconnect for 90 s on a minion
should recover within 180 s", that's a test assumption, not a Salt
contract. The current failover takes ~3 min on the observed path; the
test window is 180 s. The test needs to either (i) extend
`RECOVER_STANDARD_SEC` for the specific fault scenarios that reset
minion→master TCP sessions, or (ii) tune `tcp_keepalive_idle` in the
test minion config.

## Concerning observation worth investigating further

The signature `fd_delta=0 rss_kb_delta=0` consistently reproducing on
these specific scenarios suggests the minion really is NOT making
observable progress during the 180 s probe window. A healthy minion
under workload (ping every 5 s, grains every 15 s, state.apply every
30 s, runner every 20 s) has many sources of fd/rss fluctuation:

- `_thread_return` fork per inbound command
- scheduled `status.master` fork every 15 s
- occasional `__mine_interval` fork
- module reload on state.apply (RSS jumps ~5 MB)

For ALL of those to register no net change across 180 s, the minion is
likely running ONLY the asyncio loop body without any new jobs — i.e.,
no publish traffic is reaching it. That IS consistent with the
failover being in-flight the whole 180 s, OR with the minion sitting
in a `asyncio.sleep(60)` inside `_authenticate`'s doubled back-off
loop with `master_tries: -1`.

A `py-spy dump` on the minion mid-fault would disambiguate between
"minion is in `asyncio.sleep` waiting for retry" vs. "minion is
wedged in some other state". **This is the one probe I would spend
further budget on** — it can be run by extending the test fixture to
dump py-spy output on each `assert_reconnect` failure, keyed to the
failing scenario.

## Proposed next action (no code shipped this session)

Pick (A) + a bounded (B) on master:

1. **Test config, 3008.x+**: add `tcp_keepalive_idle: 30` (and
   `tcp_keepalive_intvl: 10`, `tcp_keepalive_cnt: 3`) to
   `tests/resiliency/compose/multimaster/minion-failover.conf` and
   `minion-hothot.conf`. This is a resiliency-test infrastructure
   change, not a Salt source change; expected to flip the failing
   mm-* tests to recovered without touching `salt/`.

2. **salt/**, **master only**, **opt-in**: add a
   `master_alive_requires_ping: False` opt that, when True, makes
   `status.master` additionally send a short-timeout `_minion_event`
   ping. Default False on both master and 3008.x LTS. Regression test
   in `tests/pytests/unit/modules/test_status.py`.

I did not ship code for either. (B) in particular needs a wider
correctness review per `[[feedback_errors_get_teams.md]]` since it
touches the reconnect scheduler path.

## Artifacts

- `/home/dan/src/salt/agents/scratch/mm-fd0-logs/mm-failover-fast/` —
  unpacked mm-failover-fast artifact (results.jsonl, decoded minion log,
  workload logs).
- `/home/dan/src/salt/agents/scratch/mm-fd0-logs/mm-hothot-fast/` — hothot.
- `/home/dan/src/salt/agents/scratch/mm-fd0-logs/single-fast/` — single.
- `/home/dan/src/salt/agents/scratch/mm-fd0-logs/mm-failover-fast-prior/`
  — pre-rebase run for comparison.

## Key file references

- `salt/crypt.py:1241-1502` — AsyncAuth lifecycle (PR #70772 + followups).
- `salt/channel/client.py:270-311` — `authenticated` gate (correct).
- `salt/minion.py:1323-1448` — failover eval_master loop.
- `salt/minion.py:2447-2485` — connect_master teardown path.
- `salt/minion.py:5380-5448` — `__master_disconnected` handler that
  calls `eval_master(failed=True)`.
- `salt/modules/status.py:1685-1743` — `status.master` kernel-tuple
  check (the slow-detect source).
- `salt/transport/zeromq.py:2636-2658` — `SaltReqTimeoutError` →
  `_reconnect()` on the request client.
- `tests/resiliency/lib/topology.py:599-626` — `sample_container`
  returning `MinionSample(0,0)` on pid-lookup miss (this is why
  `fd_delta=0, rss=0` appears on a failing probe even when the
  container is running; the signature is **not** evidence of a wedge).
- `tests/resiliency/lib/topology.py:1098-1183` — `assert_reconnect`
  union-across-masters probe loop (180 s window, 5 s between sweeps).
- `tests/resiliency/durations.py:60-62` — `RECOVER_STANDARD_SEC=180`.
- `tests/resiliency/compose/multimaster/minion-failover.conf` — the
  minion config whose TCP keepalive is defaulted (would benefit from
  the (A) tweak).
