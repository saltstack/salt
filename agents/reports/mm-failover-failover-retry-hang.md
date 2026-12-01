# mm-failover-fast residual hangs after the TCP keepalive fix

Branch: `3008.x` @ `6b85a659532` (keepalive fix applied).
CI: https://github.com/dwoz/salt/actions/runs/46624743618 job 142563466416
(`resiliency-test (multimaster-failover, fast)` — failed).
Sibling that PASSED on the same run: `resiliency-test (multimaster-hothot, fast)` (job 142563466034).

## TL;DR

The keepalive fix is working — the kernel reaps the dead socket in ~60 s and
`status.master` fires `__master_disconnected`. The REMAINING hang is a
different, deeper bug on the **re-connect** path: when every candidate master
is temporarily unreachable at the FIRST re-resolve (expected during the fault
window), `MinionBase.eval_master` raises `SaltClientError("No master could be
resolved")` from its pre-loop `master_uri_list` build, and the disconnect
event handler in `Minion._handle_tag_master_disconnected` translates that
exception into `self.restart = True; self.io_loop.stop()` — which kills the
running daemon.

The minion keepalive supervisor then restarts salt-minion through a
`random_reauth_delay` (default 60 s) + fork + init cycle, and because the
resiliency tests that follow keep cycling masters (sigterm, kill, docker
restart, rolling bounce), the re-started minion keeps tripping over the next
fault before it finishes its initial sign-in. A single
`orch_docker_network_disconnect_minion` scenario cascades into "minion not
answering" for every subsequent scenario in the run, which is exactly the
`fd_delta=0 rss_delta_kb=0 missing=['mm-minion-1']` signature on all eight
listed failing tests.

## Evidence

### Compose log pinpoints the daemon death on the orch_minion scenario

`compose.log:10815-10829` (from the failing artifact at
`resiliency-multimaster-failover-fast-46624743618/artifacts/results/20261201T101637Z/compose.log`):

```
mm-salt-minion-1  | [INFO ] Connection to master mm-salt-master-b lost
mm-salt-minion-1  | [INFO ] Trying to tune in to next master from master-list
mm-salt-minion-1  | [INFO ] Moving possibly failed master mm-salt-master-b
                              to the end of the list of masters
mm-salt-minion-1  | [ERROR] DNS lookup or connection check of 'mm-salt-master-a' failed.
mm-salt-minion-1  | [ERROR] DNS lookup or connection check of 'mm-salt-master-b' failed.
mm-salt-minion-1  | [ERROR] No master could be resolved           <-- raise
mm-salt-minion-1  | [ERROR] Task was destroyed but it is pending!  <-- loop dies
mm-salt-minion-1  | task: <Task pending name='Task-19' coro=<PubServer._drain_loop() ...>
mm-salt-minion-1  | [INFO ] Setting up the Salt Minion "mm-minion-1"  <-- supervisor refork
```

The last `"Minion is ready to receive requests!"` line BEFORE this block has a
jid encoded 09:52:16 UTC. The FIRST jid from the re-forked minion is
`20261201102901074495` — **10:29:01 UTC, a 37-minute outage.** Every
intervening scenario (seven scenarios, four of which touch masters) had no
minion to probe, so each one records `outcome=failed reconnect=-1
missing=['mm-minion-1']`.

### Why the first re-resolve is empty

`orch_docker_network_disconnect_minion` runs `docker network disconnect` on
the minion container for `PHASE_DURATION_SEC` (90 s, per
`tests/resiliency/durations.py:48`). While disconnected:

1. The pub channel's long-running ZMQ socket stays ESTABLISHED (no FIN/RST).
2. After `tcp_keepalive_idle=30 + 3*10 = 60 s` the kernel reaps the tuple.
3. `status.master` (15 s scheduler) sees `remote_port_tcp()` no longer lists
   the master, fires `__master_disconnected`
   (`salt/modules/status.py:1731-1741`).
4. `Minion._handle_tag_master_disconnected` closes the pub/req channels and
   calls `self.eval_master(opts=self.opts, failed=True)`
   (`salt/minion.py:5394`).
5. `eval_master` enters the `isinstance(opts["master"], list)` branch,
   rebuilds `local_masters`, then loops through them calling
   `resolve_dns(opts, False)` (`salt/minion.py:1348-1359`).
6. Since the minion is still network-disconnected, EVERY `resolve_dns` call
   fails with `SaltClientError` — the fallback-to-127.0.0.1 is suppressed on
   the failover path (`resolve_dns(opts, False)`).
7. `opts["master_uri_list"]` is empty → **line 1361-1364 raises
   `SaltClientError("No master could be resolved")`**, skipping the
   per-iteration retry loop at lines 1404-1484 entirely.

### Why that raise turns into a daemon exit

`Minion._handle_tag_master_disconnected` wraps the `eval_master` call in
`try: ... except SaltClientError: pass` (`salt/minion.py:5399-5400`) and
then checks `self.connected`. Because `eval_master` raised BEFORE entering
the connection loop, `self.connected` is still False from the handler's own
assignment at line 5361. Lines 5468-5470 then fire:

```python
else:
    self.restart = True
    self.io_loop.stop()
```

`salt.scripts.minion_process` exits with `SALT_KEEPALIVE`. The outer
supervisor in `salt.scripts.salt_minion` sleeps `random_reauth_delay` (1-60 s
random) + 2-12 s and re-forks. The newly-forked minion runs the INITIAL
sign-in path (`MinionManager._connect_minion` at `salt/minion.py:2068`),
which has its OWN backoff-retry loop (`asyncio.sleep(auth_wait)` on
`SaltClientError`). That loop keeps retrying until masters are reachable —
but by then the resiliency suite has moved on and the next scenario is
already timing out.

### Why mm-hothot survives the same fault class

`master_type=str` with a list value keeps ONE child Minion per master
(`MinionManager._spawn_minions` at `salt/minion.py:2037-2066`). Each child
owns a single-master opts dict, and single-master mode takes the branch at
`salt/minion.py:1487-1558` — a bare `while` loop with `tries` retry
semantics that does NOT have the pre-loop "resolve-all-masters-or-raise"
check. During the same 90 s network disconnect, each hothot child just sits
in `pub_channel.connect()` → `SaltReqTimeoutError` → retry, and the OTHER
child (bound to the non-affected master if there is one, or just a second
retry window) continues to be reachable once the minion reconnects. No
daemon exit.

### Reconnect-loop timing (observed)

When the minion DOES stay alive and cycles through failover, the per-master
auth attempt takes ~8 s (``auth_timeout=5`` + the socket teardown / reconnect
ceremony). With `random_master=True` alternating a / b, and both masters
reachable but either one temporarily rejecting (e.g., master-a mid-restart),
a full recovery takes 15-20 iterations = 2-4 minutes — past the 180 s
`RECOVER_STANDARD_SEC` cap. That is the same slow-recovery pattern
`agents/reports/mm-failover-fd0-hang.md` flagged, and the fix below reduces
its impact by eliminating the daemon-exit path that currently truncates the
in-process retry cadence to a process-restart cadence.

## Root cause

`salt/minion.py::MinionBase.eval_master` at `3008.x@6b85a659532` lines
1361-1364:

```python
if not opts["master_uri_list"]:
    msg = "No master could be resolved"
    log.error(msg)
    raise SaltClientError(msg)
```

The pre-loop `master_uri_list` build (lines 1348-1359) runs `resolve_dns`
ONCE per candidate master. On `master_type=failover` the per-candidate call
is `resolve_dns(opts, False)` — no 127.0.0.1 fallback. During a transient
fault where every candidate is unreachable at this one instant, the list
ends up empty and the function raises.

This is correct behaviour for the INITIAL sign-in (`failed=False`), where
`MinionManager._connect_minion` already has a `SaltClientError`-catching
retry wrapper that does `asyncio.sleep(auth_wait)` and loops. The wrapper is
the authoritative backoff, and the early-raise lets it tick without this
coroutine eating the io_loop time inside its own inner retry.

It is the WRONG behaviour for the RE-CONNECT path (`failed=True`), where
`Minion._handle_tag_master_disconnected` catches the exception with `pass`
and then shuts the io_loop down.

**This is salt-side, not test-side.** A minion that is briefly isolated from
its masters (for less than the 180 s recovery window the resiliency tests
exercise) must not exit its daemon process just because the first DNS
re-check turned up empty.

## Fix

`salt/minion.py` — differentiate the `failed=True` (re-connect) branch from
the `failed=False` (initial sign-in) branch inside the `master_uri_list`
empty check. On re-connect, log a warning and fall through to the retry
loop below, which already handles per-iteration `resolve_dns` failure with
a `continue` (line 1420-1423) and sleeps `acceptance_wait_time` between
passes (line 1408). Under `master_tries=-1` (the resiliency failover
config), the loop will keep re-resolving every candidate until one answers,
and until that happens the io_loop stays live to service other coroutines
(scheduler, event bus) instead of shutting down for a supervisor-driven
process restart.

Diff is one hunk, additive (preserves the initial-sign-in short-circuit):

```python
if not opts["master_uri_list"]:
    if not failed:
        msg = "No master could be resolved"
        log.error(msg)
        raise SaltClientError(msg)
    log.warning(
        "Could not resolve any master in %s during failover "
        "re-connect; the connection loop will keep retrying "
        "every %ss until one answers.",
        opts["local_masters"],
        opts["acceptance_wait_time"],
    )
```

The retry loop below (lines 1404-1484) is unchanged — it already handles
per-master `SaltClientError` and continues; it already loops forever under
`master_tries=-1`; and it sleeps `acceptance_wait_time` between full passes
so the minion does not spin.

## Regression test

Added to `tests/pytests/unit/test_minion.py`:

- `test_eval_master_failover_reauth_survives_all_dns_failure` — simulates
  a transient outage via a stubbed `resolve_dns` that fails every call for
  the first two passes and then recovers. Calls
  `minion.eval_master(opts, failed=True)` with `master_type=failover,
  master_tries=-1, acceptance_wait_time=0`. Asserts the call returns a
  live master instead of raising `SaltClientError`, and that the retry
  warning was emitted.

- `test_eval_master_initial_sign_in_still_raises_on_all_dns_failure` —
  counterpart that verifies `failed=False` still raises, so a future
  refactor cannot accidentally disable the initial-sign-in short-circuit
  that `MinionManager._connect_minion`'s wrapper depends on.

Pre-fix, the first test fails with
`SaltClientError("No master could be resolved")`; post-fix both pass.

```
$ venv314/bin/python -m pytest tests/pytests/unit/test_minion.py \
    -k eval_master -v
...
test_eval_master_failover_reauth_survives_all_dns_failure PASSED
test_eval_master_initial_sign_in_still_raises_on_all_dns_failure PASSED
test_eval_master_random_master_warning_suppressed_for_multimaster PASSED
test_eval_master_random_master_warning_for_real_single_master PASSED
test_eval_master_single_master_closes_pub_channel_on_failure_68901 PASSED
================ 5 passed, 163 deselected ================
```

Reverting the salt/minion.py hunk and re-running the first test confirms
it fails with the expected `SaltClientError("No master could be resolved")`,
so the test is tracking the behaviour under test and not merely passing on
accident.

## Scope / next steps

- This fix removes the daemon-exit path for the single most-reported
  cascade (one minion-side disruption → 8 downstream failures). It does
  NOT shorten the per-master auth-timeout cadence, so slow recoveries
  that bump up against the 180 s window (the other class of mm-failover
  failure described in `agents/reports/mm-failover-fd0-hang.md`) will
  still happen under heavy churn. Shortening `auth_timeout`/`auth_tries`
  on the resiliency minion config is a possible follow-up, but it would
  be a config knob tweak on the resiliency suite, not a salt-code
  change, and belongs in a separate commit.

- The resiliency compose for mm-failover does NOT set `restart:
  unless-stopped` on the minion container. The `MinionKeepAlive`
  supervisor inside salt-minion handles the keepalive restart on
  `SALT_KEEPALIVE` exit, which is why the container stays up even
  though salt-minion exits — but the ~70 s supervisor backoff is still
  the dominant source of lost test window. With this fix the minion no
  longer exits on the first all-DNS-fail, so the supervisor backoff is
  no longer on the hot path.

- Local repro of the full mm-failover compose was not necessary to
  diagnose: the compose.log from the CI artifact is complete for the
  first-failure window (it rotates later as the state-churn workloads
  fill the 60 MB ring, but the critical 09:52 transition is captured
  intact at `compose.log:10815`). The fix is covered by the unit-level
  regression test above.

## Per-feedback discipline

- Salt-perspective: the change is in `salt/minion.py`, not a host-side
  tune. (`[[feedback-salt-perspective-fixes]]`.)
- Regression test paired with the fix. (`[[feedback-bugfix-requires-test]]`.)
- Local commit only on `3008.x`, no push. (`[[feedback-no-prs-commit-local]]`.)
- No `pytest.mark.skipif` to dodge the issue. (`[[feedback-no-preexisting-failures]]`.)
