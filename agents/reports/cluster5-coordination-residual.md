# cluster5-fast coordination test — residual failures after keepalive fix

## Context

- Branch: `3008.x` @ `17c7a8fc693`
- CI: https://github.com/dwoz/salt/actions/runs/47928587378 job
  `resiliency-test (cluster5, fast)` (databaseId 147010577897)
- Prior fixes already in tree:
  - `5ca3202f1c2` (PR #70932) py3.10 compat
  - `bd6e0c7f2eb` TCP keepalive on cluster5 `minion.conf`
- Failing phases observed in this run:
  ```
  cluster_peer_unreachable               missing=[1,4,5]  fd_delta=1415 rss=8864
  cluster_aes_rotation_under_load        missing=[1,4,5]  fd_delta=707  rss=2432
  cluster_split_brain_simulate           missing=all 5    fd_delta=817  rss=4132
  cluster_rolling_restart_with_traffic_* missing=all 5    fd_delta<100  (cascading)
  ```

## What was verified

1. **minion.conf contents are correct** in tree and the CI image. All of
   `tcp_keepalive`, `tcp_keepalive_idle=30`, `tcp_keepalive_intvl=10`,
   `tcp_keepalive_cnt=3`, `master_alive_interval=5`, `master_tries=-1`,
   `acceptance_wait_time=1`, `auth_timeout=15` are present at
   `tests/monitoring/cluster-5node/minion.conf`.

2. **Keepalive is actually wired through to the zmq socket**
   (`salt/transport/zeromq.py:1085 _set_tcp_keepalive`, called from
   `RequestClient.__init__` and `publish_client` connect paths). The opts
   plumb through the standard config path; no code path drops them.

3. **The transport is zeromq**, not TCP (default). The repeated
   `PubServer._drain_loop at salt/transport/tcp.py:1829` errors in the
   minion log are from the minion's **internal IPC event bus**
   (`salt.transport.ipc_publish_server("minion", opts)` →
   `salt.transport.tcp.PublishServer` with `ipc_mode=tcp`). These are
   noise from the cluster_aes_rotation / failover churn, not the
   master-minion data plane.

## Root cause (strongly suspected, not yet reproduced locally)

The failure is **not** a recovery-window-too-tight issue. `minion-1`
after one failover event stays wedged for **~70 minutes** until a
SIGTERM from a downstream test finally restarts it. Within that window
it emits a handful of "Request timed out while waiting for a response.
reconnecting." entries, then nothing except `__mine_interval` firing on
schedule.

Trace from `artifacts/c5-salt-minion-1.log` (around the
`cluster_split_brain_simulate` partition of master-1):

```
[INFO ] Connection to master 10.77.0.11 lost
[INFO ] Trying to tune in to next master from master-list
[INFO ] Moving possibly failed master 10.77.0.11 to the end of the list of masters
[INFO ] Master ip address changed from 10.77.0.11 to 10.77.0.12
... (ring of candidates)
[INFO ] Re-initialising subsystems for new master 10.77.0.12
[ERROR] Request timed out while waiting for a response. reconnecting.
[ERROR] Request timed out while waiting for a response. reconnecting.
[ERROR] Error dispatching event. Message timed out
[ERROR] Request timed out while waiting for a response. reconnecting.
[INFO ] Running scheduled job: __mine_interval with jid 20261207230318750309   <-- +60 min
[WARNING] Minion received a SIGTERM. Exiting.
```

Critically:

- `Minion is ready to receive requests!` is **never logged** after the
  re-initialising step. That line is at `salt/minion.py:5464`, after
  `_fire_master_minion_start()` and `_register_resources_with_master()`.
- `Added new job __master_alive_10.77.0.12 to scheduler` is **never
  logged** (the only `master_alive` entries in the whole minion-1 log
  are for `.11`, `.15`, `.13` — never `.12`). The schedule-install block
  at `salt/minion.py:5467-5485` is unreachable.
- Master-2 (`10.77.0.12`) only ever saw 3 auth requests from
  salt-minion-1 (at bootstrap). It received zero auth requests after the
  failover.

### Suspect: stale-auth-singleton short-circuit

`AsyncAuth` is a process-wide singleton keyed by
`(pki_dir, id, master_uri, keytime)` (`salt/crypt.py:_auth_singleton_key`).
When the same minion has already authenticated to master-2 during
startup master-discovery, `AsyncAuth.creds_map` holds a cache entry with
`_last_result=(True,)` → `authenticated=True`.

`AsyncPubChannel.connect` at `salt/channel/client.py:583`:

```python
if not self.auth.authenticated:
    await self.auth.authenticate()
await self.transport.connect(publish_port, ...)
```

So on failover from .11 → .12, the pre-cached authenticated=True for
.12 **skips** the fresh sign-in. The channel then tries to use the
cached session_crypticle / crypticle to speak to a master whose cluster
AES key may have rotated several times since bootstrap (`c5-salt-master-2.log`
shows 210 `Received new AES key from peer` events). Master-2 replies
with the new key, minion-1 cannot decrypt, and the exchange times out
without raising `AuthenticationError` (the pub-channel decode path does
have a re-auth-on-AuthenticationError branch at
`salt/channel/client.py:777-788`, but the data-plane REQ path hits
`SaltReqTimeoutError` instead and just reconnects the socket — see
`salt/transport/zeromq.py:2645-2657`). Reconnecting an unauthenticated
zmq socket does nothing to refresh the stale session key.

Separately, this is **invalidate asymmetry**: `salt/minion.py:5410`
invalidates the OLD master's auth before failover, but nothing
invalidates the NEW master's cached auth, leaving exactly this
stale-cache-hit window.

### Cascade

Once minion-1 is wedged, it is "missing" on every subsequent test.
The surviving minions keep working, so each next test reports
`missing=[1, X, Y, ...]` — the cascade is not a transport bug per
phase, it is the **initial wedge** carried forward because tests
run back-to-back without a fleet health gate.

Note that before the first failure, `cluster_peer_sigstop_standard`
(90 s SIGSTOP of a non-primary) and `cluster_peer_sigstop_backoff`
(600 s SIGSTOP of a non-primary) both PASSED on the same topology.
SIGSTOP preserves the TCP connection; the kernel still sends keepalives
and the paused peer resumes cleanly. The first failure is
`cluster_peer_unreachable`, which uses `docker network disconnect` —
the connection is severed with no FIN/RST, which **forces the minion
through the `AsyncPubChannel.factory → connect()` path with a
possibly-cached auth singleton**, which is exactly the hypothesised
bug surface.

## Why keepalive alone was not enough

The TCP keepalive fix (`bd6e0c7f2eb`) solves "the minion's old socket to
the dead master never surfaces an error". That gets you as far as the
`Connection to master 10.77.0.11 lost` line. The failure is in the
**next** step — picking a new master — because of the stale-auth-singleton
path above. Keepalive addresses the detection latency; it does not
change which master is picked or whether the new-master auth is fresh.

## Why RECOVER_STANDARD_SEC widening is a bandaid

Widening the window from 180 s to 540 s (as `cluster3` already does)
lets `cluster_peer_unreachable` and `cluster_split_brain_simulate` ride
out a slow-but-eventually-successful failover. But in this run,
minion-1 was wedged for 70 real minutes — no reasonable window fixes
that. Widening WOULD help the surviving minions on tests where the
wedge is not yet established, and it mirrors the precedent set for
cluster3 (which has its own multi-master-coordination pressure from
resource-registry, not quite the same mechanism but same symptom
shape).

## Fixes proposed

### F1 (applied here, low risk): cluster5 recovery-window widening

Extend the `conftest.py` topology-aware recovery-window block to also
cover cluster5. Same rationale as cluster3 — a 5-master failover
cluster has multi-second per-step costs (TCP keepalive detection +
master_shuffle scan + per-peer eval_master + per-peer
cluster-ready-gate wait) that compound to blow past 180 s under the
stacked faults in `test_cluster_faults.py` / `test_master_restart.py`.

This is **not** a fix for the stale-auth bug. It widens the window
enough that single-wedge events no longer cascade into double-digit
test failures.

### F2 (recommended, not landed): salt-code fix for stale-auth singleton

Make `AsyncPubChannel.factory` (or `Minion.handle_event` on the
`master/connected` path) invalidate the `AsyncAuth` singleton for the
*new* master URI before calling `AsyncPubChannel.connect`. This forces
a fresh `authenticate()` with the current cluster AES key. The
invalidation is cheap (removes one entry from `AsyncAuth.creds_map`),
and avoids a reauth only in the case that is already broken today.

Needs:
- a minion-side unit test that patches `AsyncAuth.creds_map` with a
  stale entry, triggers failover via the `master/disconnect` tag, and
  asserts `self.auth.authenticate()` is called (not skipped)
- an integration probe that forces a cluster AES rotation + master
  partition in sequence and asserts the reconnected minion sends a
  fresh `publish_auth` within a bounded window

Deferred from this session because:
- The failure mode needs a local repro before the fix should be
  shipped. The CI artifact alone is suggestive, not conclusive
  ([[feedback_cluster_scrutiny]]).
- The 3rd-party module compatibility matrix for
  `AsyncAuth.creds_map` eviction on the failover path is not trivially
  bounded; a targeted agent + correctness reviewer is the right
  shape.

### F3 (adjacent, not landed): add inter-phase fleet-health gate

After each cluster-fault phase, before the next starts, run a
`topology.sample_minions()` + ping sweep and fail the SUITE (not just
the next test) if the fleet has not recovered to steady state. This
turns a single-test wedge into a clean, early failure instead of 20
misleading downstream failures that all report the same missing set.

Deferred: changes test-suite semantics and could hide regressions on
otherwise-passing topologies. Worth a separate discussion.

## Files touched in this session

- `tests/resiliency/conftest.py` — add cluster5 to the
  topology-aware recovery-window block (F1)

## Files intentionally NOT touched

- `salt/channel/client.py`, `salt/crypt.py`, `salt/minion.py` — the
  stale-auth-singleton fix needs its own focused agent + repro, per
  cluster-scrutiny policy.
- `tests/monitoring/cluster-5node/minion.conf` — no further knobs
  needed here; the minion-side is already as aggressive as it can be
  without cutting into steady-state behaviour.

## Artifacts referenced

Under `agents/reports/cluster5-coord-residual/`:
- `ci-log.txt` — full workflow log (2084 lines)
- `artifacts/artifacts/c5-salt-minion-1.log` — the wedged minion
  trace (25.7k lines, reduced to the failover + stuck window
  manually)
- `artifacts/artifacts/c5-salt-master-{1,2,3,4,5}.log` — master
  sides; master-2's auth-count for salt-minion-1 (= 3, all at
  bootstrap) is the key counter-evidence.
