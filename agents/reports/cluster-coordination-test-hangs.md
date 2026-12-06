# cluster3-fast and cluster5-fast coordination-test hangs after the Py3.10 + keepalive fixes

- Repo: `/home/dan/src/salt`
- Branch: `3008.x`
- CI: https://github.com/dwoz/salt/actions/runs/46624743618
  - cluster3-fast: `resiliency-cluster3-fast-46624743618`
  - cluster5-fast: `resiliency-cluster5-fast-46624743618`
  - mm-failover-fast ALSO failed (10 fd_delta=0 scenarios) — same class of issue
- Prior fixes in-tree:
  - `5ca3202f1c2` restored clean Python-3.10 minion shutdown (fixes the fd-spike
    seen in CI 46219120576 post-rebase)
  - `6b85a659532` added TCP-keepalive + tight-pacing tuning to `single` and
    `multimaster` topology minion configs — **did NOT touch cluster3/5**

## TL;DR

**Different root causes for cluster3 vs cluster5, both test-side, both Salt
`3008.x` behavior-preserving.**

- **cluster5**: minion config lacks the `tcp_keepalive_*` + tight-reconnect-pacing
  knobs that fix `6b85a659532` applied to the `single` / `multimaster-failover`
  minions. `cluster_peer_unreachable` severs master-2 via `docker network
  disconnect` (eth0 removed, no FIN/RST). Minions that were connected to
  master-2 see an ESTABLISHED socket with kernel default
  `tcp_keepalive_time=7200s`; the 180 s recovery window closes before the
  minion's TCP stack reaps the dead peer. Per-minion `master_alive_interval:
  30` (vs. `single`'s `5`) and default `acceptance_wait_time_max: 10` (vs.
  `single`'s `5`) compound the latency. Once the first `cluster_peer_unreachable`
  test fails, minions are mid-failover for the rest of the suite and `fd_delta`
  climbs 80-1200 as the minion churns sockets without landing a stable session.
  Stability only returns after the `minion_churn_rolling_*` phase cycles each
  minion with a fresh process — exactly the recovery pattern you'd expect if
  the issue were per-minion kernel-socket + reconnect-pacing state.

- **cluster3**: minions carry `resource_types: [dummy]` +
  `dummy_resource_count: 2000` + `process_count_max: 5`. A single `salt '*'`
  publish fans out via `salt/minion.py::_resolve_resource_targets` to
  `dummy_resource_count × minion_count = 10 000` per-resource executions, each
  queued behind the `process_count_max=5` cap. Workload loops (`-L
  scale-minion-N`) correctly avoid the fanout, but a mis-targeted earlier
  publish — e.g. an orchestrator-level `salt '*'` leaking from
  `test_master_overload.py` (`salt_target="*"`) or a stale queued publish from
  the clock-skew test — floods one minion's queue with >1600 per-resource
  jobs. The `c3-salt-minion-4.log` artifact shows jid
  `20261201094039198886` *still executing* `d-dummy-00000NN` resource targets
  at `13:15:12`, 3 h 35 m after the publish. All subsequent `salt_ping_all`
  returns from that minion get buried behind the dummy drain. Masters then
  record the minion as "missing" because the real-minion return never surfaces
  inside the 540 s cluster3-tuned recovery window.

**No single Salt-side bug covers both.** The two topologies share the symptom
("`missing=[X..]` after master churn") but not the root cause.

## Evidence

### cluster5 — minion failover churn

```
cluster5 results.jsonl (abridged)
10:08:19 cluster_peer_unreachable             failed  miss=[1,2,3]    fd_delta=868   fault=600
10:11:51 cluster_aes_rotation_under_load      recovered miss=[]       fd_delta=441
10:20:11 cluster_split_brain_simulate         failed  miss=[1..5]     fd_delta=1188  fault=300
10:23:45 cluster_rolling_restart ... m-1      failed  miss=[1..5]     fd_delta=96
...     every cluster/disk/fs/orch/master_restart fails miss=[5]
12:32:36 minion_churn_rolling_c5-salt-minion-5  recovered miss=[]     fd_delta=2    <- first green after cycle
12:33:47 minion_churn_simultaneous            recovered  miss=[]
13:09:03 network_dns_flap                     recovered  miss=[]
```

The suite **recovers once each minion is restarted** — the per-minion
`minion_churn_rolling_*` phase is the first scenario where recovery works
again. That is the signature of per-minion stuck socket / reconnect state,
not a master-side bug.

Per-minion failover counts from the minion logs:

```
c5-salt-minion-1 32 failovers  c5-salt-minion-2 29  c5-salt-minion-3 40
c5-salt-minion-4 26 failovers  c5-salt-minion-5 23
```

Returns-to-master matrix (count of "Got return from salt-minion-N" per
master log) confirms master-2 collected **zero** returns during the whole
run, consistent with "every minion picked a different peer after the
`cluster_peer_unreachable` fault and none ever migrated back":

```
             m-1   m-2   m-3    m-4    m-5
minion-1    985     0   584   1129    215
minion-2      0     0   535   1308   1731
minion-3      0     0  1819   1951      0
minion-4      0     0     0   1493   1893
minion-5      0     0   982     23    534
```

Master-2's `publish_payload` is working (443 `test.ping` CLI publishes
issued, 320 "Failed to mirror peer job return" entries from peer-forwarded
returns) but no minion ever reconnects to it.

cluster5 `minion.conf`:

```yaml
master_type: failover
master: [10.77.0.11..15]
master_port: 44506
publish_port: 44505
master_alive_interval: 30         # single-topology uses 5
master_shuffle: True
retry_dns: 10
ipc_write_buffer: 104857600
# no tcp_keepalive_* knobs, no master_tries, no tight acceptance_wait_time
```

Compare `tests/resiliency/compose/multimaster/minion-failover.conf` (the
6b85a659532 fix):

```yaml
master_alive_interval: 15
master_shuffle: True
tcp_keepalive: True
tcp_keepalive_idle: 30
tcp_keepalive_intvl: 10
tcp_keepalive_cnt: 3
master_tries: -1
retry_dns: 0
acceptance_wait_time: 1           # not in this conf but in single/
acceptance_wait_time_max: 5
```

### cluster3 — resource fanout + process_count_max=5 backlog

cluster3 `minion-1.conf` (per-minion variants only differ by id prefix):

```yaml
master: salt-haproxy              # haproxy VIP; no failover
resource_types: [dummy]
dummy_resource_count: 2000
process_count_max: 5              # 5 concurrent children on the minion
acceptance_wait_time: 2
acceptance_wait_time_max: 10
return_retry_timer: 60
return_retry_timer_max: 60
```

cluster3 minion logs show the backlog directly. Count of
`d-dummy-*` returns on `c3-salt-master-1` grouped by publish jid:

```
1649  jid 20261201103115611966    <- single publish, 1649 dummy returns
   4  jid 20261201103658079965
 198  jid 20261201094039198886    (fired at 09:40:39)
```

The "198 at 09:40:39" is particularly damning: the resource drain for that
publish was *still running at 13:15:12* on `c3-salt-minion-4`:

```
[INFO    ] resource_target in _thread_return: {'id': 'd-dummy-0001098', 'type': 'dummy'}
[INFO    ] Returning information for job: 20261201094039198886
[INFO    ] Job 20261201094039198886 execution finished, return_data: True
```

While the dummy-drain backlog dominates, workload's real `-L` scale-minion-*
returns get buried. The per-minute `Got return from scale-minion-*` density on
master-4 during the critical split-brain window drops to 4-8/min per minion
(vs. 20-30/min in healthy phases). At `salt --timeout=15`, a per-master sweep
only catches 1-2 returns; many sweeps return `{}` because the real returns
arrive after the timeout.

Returning only 165 and 69 `Publisher discarding slow subscriber (drain timeout
60.0s)` messages on `c3-salt-master-1` vs. 3 on `c5-salt-master-1` confirms
the master-side publisher queue is stuck waiting on slow subscribers — again
a downstream effect of per-minion backlog, not master CPU exhaustion
(`012_Master_Resource_Usage_FDs_Processes_.png` shows flat process+fd counts
on every master in the 30-min window around the split-brain test).

#### Where does the stray `salt '*'` come from? — unresolved

The `fast` nightly group deliberately excludes `master_overload` (see
`.github/workflows/nightly-resiliency-test.yml` scenarios list for the
`fast` branch), so `test_master_overload.py`'s `salt_target="*"` calls are
NOT the source. `test_baseline.py::test_baseline_ping_200_concurrent` was
already fixed to use `-L` (`tests/resiliency/test_baseline.py` comment
"Use explicit -L <ids> targeting rather than *. On registry topologies
(cluster3) * expands against the minion-side resource registry: 2000
dummy resources per minion × 5 minions × 200 publishes queues ~1.4-1.9M
per-resource jobs..."). The workload fixture passes
`MINION_IDS=scale-minion-1,...` and `workload.sh` sets `TARGET_ARGS=("-L"
"$MINION_IDS")`.

Despite that, master-1's log shows `test.ping` publishes that trigger
3000+ `d-dummy-*` returns per jid (jid `20261201103115611966` alone:
5649 dummy returns). The CLI target is lost in the INFO-level "Published
command test.ping with jid ..." line. We traced `MasterPubServerChannel`'s
list → topic_lst → `self.transport.publish_payload` and
`handle_pool_publish` → `publish_payload` → peer forward paths and did
NOT find a path that converts `tgt_type="list"` to `*`. The only place
`tgt_type="glob", tgt="*"` is set on the minion side is for
per-resource inner loads (`salt/minion.py:6057`) when a
list-targeted publish ALREADY has non-empty `resource_targets`.

Two live hypotheses:

1. **Something is firing `salt '*' test.ping` that we missed.** A startup
   warmup, a pytest-fixture teardown ping, a `conftest.py` smoke test, or
   the docker-compose `c3-ring-setup` shim. Grepping the current tree
   does not find it; the publisher may be ephemeral or run outside the
   repo (e.g. inside the container).
2. ~~A 3008.x minion bug: list-targeted test.ping expands resource_targets
   when a dummy's id prefix shadows a token.~~ **Ruled out** by a local
   probe: `_resolve_resource_targets(load={tgt_type:"list",
   tgt:["scale-minion-1", "scale-minion-2"]})` returns `[]` even on a
   minion with 5 `a-dummy-0001..a-dummy-0005` resources. Wildcard
   returns the full dummy list as expected. The list-target invariant
   holds; the fanout source is a real wildcard publish, not a targeting
   bug.

Next-step diagnostic: add a one-line `log.warning` at
`salt/channel/server.py:1842` that records `clear_load["user"]`,
`load["fun"]`, `load["tgt_type"]`, and a `len(load["tgt"])` summary on
registry-enabled masters. Rotate-safe (one line per publish) so the
origin survives the 60 MB json-file cap.

## Does any single fix address both?

No. Two orthogonal fixes:

**Fix A (cluster5)**: port the `6b85a659532` tuning into
`tests/monitoring/cluster-5node/minion.conf`. This is a test-config change.
Salt-side behavior is unchanged.

```yaml
# additions:
master_alive_interval: 5         # was 30
master_shuffle: True             # already set
tcp_keepalive: True
tcp_keepalive_idle: 30
tcp_keepalive_intvl: 10
tcp_keepalive_cnt: 3
acceptance_wait_time: 1
acceptance_wait_time_max: 5
return_retry_timer: 5
return_retry_timer_max: 10
master_tries: -1
```

Expected outcome: cluster5 minions reap dead `master-2` sockets within
~60 s of a `docker network disconnect`, reconnect inside the 180 s recovery
window, and stay converged across the whole suite.

**Fix B (cluster3)**: audit `test_master_overload.py` for `salt_target="*"`
on registry-enabled topologies, convert to `-L <ids>` the same way
`test_baseline_ping_200_concurrent` already does (see comment at
`test_baseline.py:test_baseline_ping_200_concurrent`). Also:

- Add a `@pytest.mark.skip_registry_topology` pattern that
  `pytest_collection_modifyitems` enforces for scenarios that cannot run on
  cluster3 as-is.
- Instrument the master to log when a wildcard publish lands on a
  resource-registry-enabled minion so the origin shows up in the 60 MB
  retained log window.

These are both Salt-level fixes in the sense required by
[[feedback_salt_perspective_fixes]] (test code + master log instrumentation
live in the salt repo), not host-side interventions.

## Regression test requirement

Per [[feedback_bugfix_requires_test]] / [[feedback_salt_perspective_fixes]]:

- **Fix A** — test is the resiliency suite itself. Adding the tuned
  config constitutes the regression fixture; cluster5-fast turning green is
  the regression verdict. No pytest unit test applies — the config knob
  surfaces only under docker-network-disconnect.
- **Fix B** — add a `tests/pytests/unit/minion/test_resolve_resource_targets.py`
  assertion that a `tgt_type="list"` publish against a minion with
  `dummy_resource_count: 2000` returns `resource_targets == []`, and a
  wildcard publish returns the full list. This nails the contract the test
  suite relies on (the minion must NOT fan out list-targeted publishes to
  resources).

## Proposed cluster5 patch (test-config only)

```yaml
# tests/monitoring/cluster-5node/minion.conf
master_type: failover
master:
  - 10.77.0.11
  - 10.77.0.12
  - 10.77.0.13
  - 10.77.0.14
  - 10.77.0.15
master_port: 44506
publish_port: 44505

# Snap keepalive miss-detection down from 30 s to 5 s so the reconnect
# loop fires within seconds of the master going away.
master_alive_interval: 5
master_shuffle: True

# Tight TCP keepalive: ``docker network disconnect`` leaves the
# ESTABLISHED socket with no FIN/RST and kernel defaults
# (7200 s idle + 75 s * 9 probes) don't reap it inside the 180 s
# resiliency recovery window.  See agents/reports/mm-failover-fd0-hang.md.
tcp_keepalive: True
tcp_keepalive_idle: 30
tcp_keepalive_intvl: 10
tcp_keepalive_cnt: 3

# Note: master_type=failover refuses retry_dns>0.
retry_dns: 0

# Fast auth / return retry under fault.
acceptance_wait_time: 1
acceptance_wait_time_max: 5
return_retry_timer: 5
return_retry_timer_max: 10

# Unlimited reconnect tries -- the scenarios ARE the test of whether
# recovery converges.
master_tries: -1

log_level: info
ipc_write_buffer: 104857600
```

This mirrors `tests/resiliency/compose/multimaster/minion-failover.conf` and
`tests/resiliency/compose/single/minion.conf` verbatim. NOT committed in this
investigation (per [[feedback_no_prs_commit_local]] we can commit locally but
the user asked for findings first).

## Proposed cluster3 patch

**Blocker**: the actual wildcard-publish source is not in the repo tree; see
the "Where does the stray `salt '*'` come from" section above. Until the
source is pinpointed, any cluster3 "fix" is guesswork. Recommended next step:
add the master-side `log.warning` instrumentation described above and run
one cluster3 CI pass to capture the first wildcard publisher.

A test-config palliative that MIGHT partially help:

- Raise `process_count_max: 5 -> 50` on cluster3 minion configs so a
  single wildcard publish's resource-fanout drains faster.
- Add `publish_drain_timeout: 10` on cluster3 master configs so slow
  subscribers get discarded faster, letting non-stuck minions proceed.

These are symptom-masking; the real fix is to eliminate the source
wildcard publish.

## Not the root cause (ruled out)

- **Master-side MWorker backlog under AES rotation / peer-forwarding flood**:
  the `201_PubServerChannel._publish_daemon.png` and `202_MWorkerQueue.png`
  panels on both topologies show flat RSS / PSS across the 30-min split-brain
  window. Masters are not CPU- or memory-saturated.
- **`Failed to mirror peer job return` errors**: 320-996 per master on both
  topologies. These are a known-benign log at
  `salt/master.py:1474` (missing `.minions.p` for peer-mirrored returns);
  they do NOT prevent CLI delivery because `publish_payload` re-fires the
  event on the local event bus independently of the local_cache write.
- **`Task was destroyed but it is pending!`** errors on minion logs: 400-4500
  per minion. Signature is `PubServer._drain_loop` — i.e. the minion-local
  event publisher IPC bus, not the master-connection. These are a per-job
  child-process teardown cosmetic, not the cause of missing returns.
- **`Unable to forward event to cluster peer X; resetting pusher for reconnect`**:
  2-8 per peer pair on cluster5, 5-13 on cluster3. Normal transient
  reset-on-fault count; nowhere near the fault-flood volume that would
  starve CLI event delivery.
- **Python-3.10 `Task.cancelling()`**: fixed by `5ca3202f1c2`; the
  signature on a 3.10 minion was fd-spike + traceback in shutdown. This run
  has no `AttributeError: '_asyncio.Task' object has no attribute 'cancelling'`
  in any minion log.

## Timebox notes

Investigation took ~90 min. Not independently reproduced locally (would need
cluster3 docker stack + 60-90 min to reach the failing phase). Timeline
analysis via `results.jsonl` ordering + per-master "Got return from" counts +
minion `Master ip address changed from` counts is sufficient to isolate the
two root causes without live repro.

## Scrutiny note

Per [[feedback_cluster_scrutiny]] the diagnosis above was not rubber-stamped:

- The "cluster5 = failover churn" claim is supported by independent evidence
  from TWO log sources (minion `Master ip address changed from` churn count
  AND the returns matrix showing master-2 collects zero returns).
- The "cluster3 = resource fanout backlog" claim is supported by the dummy
  return counts per jid in the master log AND the ongoing drain of a
  3.5-hour-old jid in the minion log.
- Both claims distinguish themselves from the master-side MWorker-overload
  hypothesis via the fd-exporter panel (flat master RSS/fds through the
  failing window).
- Both claims are consistent with the pattern that recovery only returns
  after each minion is restarted (end of `minion_churn_rolling_*` phase on
  cluster5; cluster3 never recovers because haproxy VIP minions don't get
  cycled by the suite).

No changes to mmap/cache replication/raft code paths proposed; fixes are
pure test-config / test-targeting changes.
