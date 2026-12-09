# Design: invalidate `AsyncAuth.creds_map` on failover reconnect

- Branch: `3008.x` @ `44c107ff951`
- Prior investigation: `agents/reports/cluster5-coordination-residual.md`
- Status: design-only, NO salt/* code changes in this document

## Problem (one paragraph)

On a `master_type: failover` minion, after a disconnect-driven failover
the minion silently keeps using the stale session crypticle that
`AsyncAuth.creds_map` cached from an earlier auth lifetime against the
same master. `AsyncPubChannel.connect` at `salt/channel/client.py:583`
reads `self.auth.authenticated` and skips `await self.auth.authenticate()`
when it is `True` — but `authenticated` is driven off `_last_result`,
which `AsyncAuth.__singleton_init__` sets from `creds_map` on every
construction. The master cluster rotates its shared AES key across the
observed lifetime (`c5-salt-master-2.log` shows 210 `Received new AES key
from peer` events in a single CI run), so the cached session key is
invalid by the time we reach for it; subsequent encrypted traffic fails
at the master and the zmq REQ path reconnects the socket without ever
refreshing auth, wedging the minion for the life of the process (CI
observation: 70 real minutes until SIGTERM).

## 1. `creds_map` lifecycle trace

### 1.1 Where it is populated

- `salt/crypt.py:1628` — inside `AsyncAuth._authenticate`, after a
  successful `sign_in`, writes `AsyncAuth.creds_map[key] = creds` when
  `new_aes or changed_aes or changed_session` is true. This is the sole
  on-the-wire population site.
- `salt/minion.py:5559` — `Minion.handle_event` on the `salt/auth/creds`
  tag writes `AsyncAuth.creds_map[tuple(data["key"])] = data["creds"]`.
  The event is fired by `_authenticate` at `salt/crypt.py:1650-1653` when
  `opts["auth_events"] is True` on the role's event bus. For a minion
  this is its own IPC bus, so the handler is effectively keeping the
  parent minion's `creds_map` in sync with creds obtained on forked job
  workers. **Important:** on a failover-mode minion, the only entries
  this handler plants are keys the minion itself has previously
  authenticated against — i.e. every master that has ever been the
  current master in this process. Entries are never removed by this
  path.
- `salt/minion.py:3247, 3514-3515` — on spawning platforms
  (`spawning_platform()` → True on Windows / macOS spawn), the parent
  passes `creds_map` to the child payload process so the forked worker
  inherits auth without a reauth round trip. Same rules as above.

### 1.2 Where it is read

- `salt/crypt.py:1261-1266` — `AsyncAuth.__singleton_init__`. When the
  singleton is first materialised for a given key it copies
  `creds_map[key]` into `self._creds`, builds `self._crypticle` and
  `self._session_crypticle`, and sets `self._last_result = (True,)`.
  From that moment on, `self.authenticated` returns True without any
  network interaction.
- `salt/crypt.py:1617-1626` — inside `_authenticate`, on a fresh sign
  in, used to decide whether the new AES/session keys differ from the
  cached ones (`new_aes` / `changed_aes` / `changed_session`).

### 1.3 Where it is cleared

- `salt/crypt.py:1301-1306` — `AsyncAuth.invalidate` clears
  `creds_map[key]` AND sets `self._last_result = None` on the live
  singleton. This is the only method that clears both the shared map
  and the singleton's in-memory latch.
- `salt/crypt.py:1604` — defensive `del AsyncAuth.creds_map[self.__key(self.opts)]`
  inside `_authenticate` when the sign-in produced no usable creds.
  Does NOT touch `_last_result`.
- `salt/minion.py:5410` — `self.pub_channel.auth.invalidate()` fires in
  `_handle_tag_master_disconnected` BEFORE `eval_master` runs. **Critical:**
  this invalidates the auth for the master the minion was just
  connected to — the OLD master, which is still reflected in
  `opts["master"]` at that point — not the master we are about to
  fail over TO.

### 1.4 Key shape

`salt/crypt.py:1057-1067` — `_auth_singleton_key(opts)`:

```python
(opts["pki_dir"], opts["id"], opts["master_uri"], keytime)
```

Each master gets its own key — `master_uri` is derived from
`opts["master"]` by `prep_ip_port(opts)` (host + port). `keytime` is
the mtime of `minion.pem` so a key rotation on the minion side
invalidates every entry at once.

**Consequence:** the fix is to invalidate exactly ONE key in `creds_map`
(the one for the master we are about to connect to), not the whole map.
That preserves cached creds for every other master in the failover
ring that we are NOT touching on this reconnect.

## 2. Stale-cache consumption path on failover

The CI trace from `agents/reports/cluster5-coordination-residual.md`
(repeated here so this doc stands alone):

```
[INFO ] Connection to master 10.77.0.11 lost
[INFO ] Trying to tune in to next master from master-list
[INFO ] Moving possibly failed master 10.77.0.11 to the end of the list of masters
[INFO ] Master ip address changed from 10.77.0.11 to 10.77.0.12
[ERROR] Request timed out while waiting for a response. reconnecting.   (× N)
[INFO ] Running scheduled job: __mine_interval ...                      (+60 min)
[WARNING] Minion received a SIGTERM. Exiting.
```

Step-by-step:

1. `salt/minion.py:5399` — `Minion._handle_tag_master_disconnected`
   logs `"Connection to master 10.77.0.11 lost"` and sets
   `self.connected = False`.
2. `salt/minion.py:5410` — `self.pub_channel.auth.invalidate()` fires.
   At this instant `opts["master"] == "10.77.0.11"`, so the key
   invalidated is `(pki, id, "tcp://10.77.0.11:44506", keytime)`. The
   `.12` entry in `creds_map` is untouched and still carries the
   `_last_result = (True,)` latch from a prior auth lifetime.
3. `salt/minion.py:5431` — `await self.eval_master(opts, failed=True, failback=False)`.
4. `salt/minion.py:1270-1287` — the `failed=True` branch moves `.11` to
   the end of the master list.
5. `salt/minion.py:1416-1438` — the failover connection loop iterates
   `opts["local_masters"]`:
   - line 1417: `opts["master"] = ".12"` (next candidate).
   - line 1418: `opts.update(prep_ip_port(opts))` rewrites
     `opts["master_uri"]` to `"tcp://10.77.0.12:44506"`.
   - line 1434: `pub_channel = salt.channel.client.AsyncPubChannel.factory(opts, ...)`.
   - That factory calls `salt.crypt.AsyncAuth(opts, io_loop=io_loop)`
     at `salt/channel/client.py:552`. The singleton is keyed on the
     NEW `master_uri`, so a fresh instance is materialised (or an
     existing weak-referenced one for `.12` is reused). Either way,
     `__singleton_init__` has already read `creds_map[.12_key]`,
     populated `self._creds` + `self._crypticle` + `self._session_crypticle`,
     and set `self._last_result = (True,)`.
6. `salt/minion.py:1438` — `await pub_channel.connect()`.
7. `salt/channel/client.py:583-585`:
   ```python
   if not self.auth.authenticated:
       await self.auth.authenticate()
   ```
   `self.auth.authenticated` is **True** because of step 5. The branch
   is skipped. No sign-in happens.
8. `salt/channel/client.py:612-614` — `await self.transport.connect(...)`.
   The zmq SUB socket opens and starts receiving publishes from
   master-2 encrypted with master-2's CURRENT session key. The
   decrypt at `salt/channel/client.py:776` catches
   `AuthenticationError`, triggers `self.auth.authenticate()` at line
   781, and that WOULD unwedge the situation — but the minion's data
   plane is dominated by request/response (REQ) traffic, which uses
   `AsyncReqChannel` via `self.req_channel` and lives at
   `salt/transport/zeromq.py:2645-2657`. That path hits
   `SaltReqTimeoutError`, not `AuthenticationError`, when the master
   drops the undecryptable payload, and the REQ transport just
   reconnects the raw socket without consulting `self.auth`. No
   re-auth is triggered; the loop continues forever.
9. Downstream symptom: `salt/minion.py:5464` "Minion is ready to
   receive requests!" is never logged; the per-master
   `__master_alive_<master>` schedule job for the new master is never
   installed; master-side auth count for this minion stays frozen at
   its pre-failover bootstrap value.

**Why the latched `_last_result` cannot "wear off":** the only sites
that clear it are `AsyncAuth.invalidate()` (which requires an explicit
caller) and `_on_sign_in_done` (which requires an in-flight sign-in
task — but we never spawn one because step 7 short-circuits). Nothing
else on the hot path touches it. The minion stays authenticated-looking
with stale keys until the process dies.

## 3. Invalidation trigger

### 3.1 Where to insert

`salt/minion.py` inside `MinionBase.eval_master`, in the per-candidate
failover connection loop, between constructing the new pub channel and
awaiting its connect:

```python
# existing (line ~1434):
pub_channel = salt.channel.client.AsyncPubChannel.factory(
    opts, **factory_kwargs
)
# NEW: force a fresh sign-in on every failover reconnect. The new
# master's AsyncAuth singleton may hold a stale creds_map entry from
# an earlier auth lifetime (prior failover away from this master, or
# the cluster rotating its shared AES key while we were connected to
# a peer). Without this invalidation, AsyncPubChannel.connect below
# reads self.auth.authenticated as True and skips authenticate(),
# wedging the minion on encrypted traffic the master can't decrypt.
if failed:
    pub_channel.auth.invalidate()
try:
    await pub_channel.connect()
```

That is a **two-line** change (one `if` + one method call). Semantically:

- `invalidate()` is a no-op when the singleton has never completed an
  auth (`self.authenticated` guard at `salt/crypt.py:1302`). It is
  idempotent and safe to call multiple times.
- `invalidate()` clears BOTH `creds_map[key]` and the live
  singleton's `_last_result`. `__singleton_init__` is NOT re-entered
  on singleton reuse, so clearing both is necessary; see §4.
- After `invalidate()`, `self.auth.authenticated` is False, so
  `pub_channel.connect()` hits the `authenticate()` branch at
  `salt/channel/client.py:584` and goes through a full sign-in,
  publishing the fresh session key the subsequent transport will use.

### 3.2 Why `eval_master` and not `_handle_tag_master_disconnected`

Two reasons:

1. In `_handle_tag_master_disconnected` we do NOT yet know which master
   the failover loop will settle on — it depends on DNS, who answers,
   master-shuffle, etc. We could invalidate every candidate in
   `opts["local_masters"]`, but that forces a reauth even against a
   master we never try to connect to on this cycle, pessimising
   `master_failback` policy and the perf optimisation the cache
   exists for.
2. The `failed=True` connection loop in `eval_master` is also the
   path used by `MinionManager._connect_minion` retries during
   initial sign-in (`sync_connect_master(failed=True)` on retry at
   `salt/minion.py:2484`). We WANT the same invalidation there too:
   a retry after a bad first attempt should not be let short-circuit
   through a stale cache. On the first attempt (`failed=False`) the
   cache is already empty (no prior auth) and the branch is skipped;
   on subsequent retries the branch fires. Safe either way.

### 3.3 Why NOT `AsyncPubChannel.connect`

Fixing it at `salt/channel/client.py:584` ("always re-auth, ignore
`self.auth.authenticated`") is tempting but wrong:

- It eliminates the one-RTT optimisation for every non-failover
  consumer of `AsyncPubChannel` (SMinion, syndic, salt-call,
  salt-cp, ...). Those consumers legitimately hit the cache on
  consecutive connects within a single process.
- It splits the policy across two files: the WHO (minion failover)
  and the HOW (pub-channel connect) get decoupled, making future
  reasoning harder.

The narrow invalidation at the failover site keeps the perf path
intact and places the policy at the only path that actually sees the
stale-cache failure mode.

## 4. Interaction with PR #70772's `_sign_in_task` lifecycle

PR #70772 introduced the per-caller-Future / shared-`_sign_in_task`
authenticate design (`salt/crypt.py:1308-1502`). The relevant
invariants and how `invalidate()` interacts:

- `invalidate()` touches `_last_result` and `creds_map`. It does NOT
  touch `_sign_in_task` or `_waiters`.
- When `invalidate()` fires on a quiescent singleton (no sign-in in
  flight): `_sign_in_task` is `None`, `_waiters` is empty,
  `_last_result` was `(True,)` → becomes `None`. The next
  `authenticate()` call at `salt/crypt.py:1350` sees
  `self._sign_in_task is None`, spawns a fresh sign-in task, adds
  the caller's future to `_waiters`, and the normal happy path
  resolves on `_on_sign_in_done`. No deadlock.
- When `invalidate()` fires concurrent with an in-flight sign-in:
  this is the interesting case. `_sign_in_task is not None`,
  `_waiters` has one-or-more futures, `_last_result` is `None`
  (invariant maintained by `authenticate` at line 1380). `invalidate`
  reads `self.authenticated` as False and short-circuits (line 1302
  guard): no state change. The in-flight sign-in completes normally,
  `_on_sign_in_done` latches `_last_result = (True,)` and populates
  `creds_map[key]`, waiters resolve. On the failover code path this
  concurrent scenario does not arise — the OLD pub_channel's auth has
  already been `.invalidate()`-d at `salt/minion.py:5410` and its
  in-flight sign-in cancelled by `_on_waiter_done`; the NEW pub
  channel is constructed fresh with no `authenticate()` call yet
  outstanding. But even if we were wrong about that: the guard at
  line 1302 makes the race benign.
- Waiter semantics preserved: because `invalidate()` does not clear
  `_waiters`, no caller's future is left dangling by our new call.

In short: the `invalidate()`-before-`connect()` sequence respects
every invariant the PR #70772 design relies on. The only new state
transition is `(authenticated, no sign-in) → (unauthenticated, no
sign-in)`, and the very next line runs `connect()` → `authenticate()`
which drives the state right back through the normal spawn path.

## 5. Semantics preserved / cost

- **Minion that never failed over:** `eval_master(failed=False)`
  on bootstrap never enters our new branch. Cache behaviour is
  unchanged. No extra round trip on steady-state.
- **Minion failing over for the first time:** `creds_map` has one
  entry (for the old, now-dead master). The new target master has no
  entry → `invalidate()` is a no-op (`self.authenticated` returns
  False, early-returns at line 1302). `connect()` then auths
  normally. Behaviour identical to today for first-ever failover.
- **Minion failing over to a master it previously auth'd against:**
  THIS is the bug case. Pre-fix: skip auth, wedge. Post-fix: `invalidate()`
  clears both `creds_map[new_master_key]` and the singleton's
  `_last_result`, `connect()` runs a sign-in, one extra RTT (the
  `auth_timeout` + `acceptance_wait_time` the minion already budgets
  for), minion comes up clean with fresh keys.
- **Minion bootstrap retry (`_connect_minion` with `failed=True`):**
  invalidation fires but is a no-op because no prior auth exists.
  Safe.
- **Cost upper bound:** one `sign_in` RTT per failover transition,
  which is already the minion's cost model for failover. The whole
  point of the cache is to skip auth within a single stable
  attachment to a master; crossing a failover boundary is exactly
  where you want fresh keys.

## 6. Alternatives considered

### 6.1 Crypticle TTL

Attach a wall-clock-TTL to each `creds_map` entry; expire after N
seconds and force reauth. **Rejected:** TTL has to be shorter than the
master-cluster AES rotation period, and that cadence is cluster-config
dependent and not visible to the minion. A too-short TTL re-auths
constantly in steady state, blowing the performance budget. A
too-long TTL preserves the wedge we are trying to fix. There is no
self-synchronising value.

### 6.2 Always force reauth in `AsyncPubChannel.connect`

See §3.3. Hurts every non-failover connect consumer for no
proportional benefit.

### 6.3 Add a `master/fresh-auth-required` tag

Have the master cluster publish a `salt/auth/creds/invalidate`
broadcast every time it rotates its session key, and have the minion
flush `creds_map` on receipt. **Rejected:** piles new protocol onto
an already complex event-bus surface, requires both-sides-upgrade to
be effective, and still has the same race (the invalidate publish
might land AFTER the next failover connect starts). Not a Salt-level
fix that is reasonable to ship on 3008.x.

### 6.4 Invalidate all candidates in `_handle_tag_master_disconnected`

See §3.2. Unnecessarily pessimises the perf path for masters the
failover loop never reaches.

### 6.5 Hook the invalidation inside `AsyncAuth.__singleton_init__`
when `opts["failed_over"]` or similar

Would require threading a flag through the factory. More moving
parts than the eval_master two-liner; same semantics.

## 7. Scope of code change

**Files touched:** one.

- `salt/minion.py` — add a two-line `if failed: pub_channel.auth.invalidate()`
  between the factory call (line ~1434-1436) and the `pub_channel.connect()`
  call (line ~1438) in `MinionBase.eval_master`'s failover branch.
  Accompanying comment documenting the stale-cache mechanism.

**Files NOT touched:**

- `salt/crypt.py` — no changes needed. `invalidate()` already has
  the right semantics (clears both `creds_map[key]` and the live
  singleton's `_last_result`). The fix is purely a call-site
  addition on the minion-side failover path.
- `salt/channel/client.py` — no changes. The `self.auth.authenticated`
  gate at line 584 stays as-is; the caller (minion failover) is
  responsible for arranging accurate `authenticated` state before
  calling `connect()`.
- `salt/transport/zeromq.py` — no changes. The REQ path's
  reconnect-without-reauth is a separate reliability concern (and
  the subject of previous CVEs); the failover fix makes it moot by
  never putting the REQ path in the stale-key state in the first
  place.

## 8. Regression test plan

### 8.1 File

`tests/pytests/unit/crypt/test_creds_map_failover_invalidation.py`
(new; mirrors the naming of sibling `test_multimaster_pubkey_cache.py`
in the same directory).

### 8.2 Test fixtures / helpers

- `_minion_opts(pki_dir, masters, current, *, failover=True)` — build
  an opts dict with `master_type: failover`, `master=<list>`,
  `master_uri=tcp://<current>:4506`, `local_masters=<list>`, the
  minimal keys `eval_master` reads (`acceptance_wait_time`,
  `master_tries`, `random_master`, `master_failback=False`,
  `retry_dns=0`, `transport=zeromq`, ...).
- `_seed_creds_map(opts, master)` — compute
  `salt.crypt._auth_singleton_key({**opts, "master_uri": f"tcp://{master}:4506"})`
  and set `AsyncAuth.creds_map[key] = {"aes": b"stale-aes-32-byte-key-........", "session": b"stale-session-key-32-byte.....", "publish_port": 4505, ...}`.
- `autouse` fixture that snapshots and clears `AsyncAuth.creds_map`
  and `AsyncAuth.instance_map` around each test to keep process-global
  state hygienic.

### 8.3 Test cases

#### `test_eval_master_failed_invalidates_stale_new_master_creds`

1. Seed `AsyncAuth.creds_map` with a stale entry for `master-2`.
2. Patch `salt.channel.client.AsyncPubChannel.factory` with a
   `MagicMock` wrapper that returns a fake pub_channel whose `.auth`
   is the real `AsyncAuth(opts)` for the current (per-iteration)
   master and whose `.connect = AsyncMock()` records, at call time,
   the current value of `self.auth.authenticated` and the current
   state of `AsyncAuth.creds_map`.
3. Build an opts object with `master_list=[master-1, master-2]` and
   `master=master-1` (as if minion was just disconnected from
   master-1), then `local_masters=[master-2, master-1]` (post-failover
   order — master-1 moved to end).
4. Call `await Minion(opts, ...).eval_master(opts, failed=True)`.
5. Assert the fake pub_channel's `.connect()` was called with
   `self.auth.authenticated == False` AND with
   `_auth_singleton_key({**opts, master_uri=tcp://master-2:4506}) not in AsyncAuth.creds_map`.
6. **Pre-fix:** this test FAILS because `.connect()` saw
   `authenticated = True` (stale creds_map entry read on singleton
   init). **Post-fix:** test PASSES.

#### `test_eval_master_bootstrap_does_not_invalidate`

1. Seed `AsyncAuth.creds_map` with a (hypothetically pre-populated)
   entry for `master-1` — e.g. simulate a test-harness scenario
   where some other code pre-populated the cache.
2. Patch the factory as above.
3. Call `await Minion(opts, ...).eval_master(opts, failed=False)`.
4. Assert the entry is STILL in `creds_map` after the call (the
   bootstrap path must not clobber a legit cache entry).
5. Guards against anyone later promoting the invalidate call out of
   the `if failed:` guard.

#### `test_invalidate_clears_both_creds_map_and_last_result`

Narrow unit test on `AsyncAuth.invalidate()` itself (regression
sentinel — if someone refactors `invalidate` to drop one of the two
state updates, our fix becomes a no-op silently). Build an
AsyncAuth, hand-set `_last_result=(True,)` and seed `creds_map[key]`,
call `invalidate()`, assert both are cleared. This is not strictly
required by the failover fix, but cheap insurance against future
regressions since we now depend critically on `invalidate()`
clearing `_last_result` on singleton reuse.

### 8.4 Why these tests cover the failing path

- The bug's observable signature is "`.connect()` runs with
  `self.auth.authenticated == True` after a failover transition".
  Test 1 asserts exactly that counterfactual: post-fix, connect sees
  `False`. The assertion is at the correct granularity — not just
  "authenticate() was called" (which could pass trivially even if
  the fix were wrong), but "authenticated is False AND creds_map is
  invalidated at connect-call time".
- Test 2 fences the bootstrap path from accidental over-invalidation.
- Test 3 fences the primitive we depend on.
- All three run as pure asyncio unit tests — no docker, no network,
  no fixtures beyond `tmp_path` for `pki_dir`. Runtime target: <1s.

### 8.5 Pre-fix vs post-fix run

- `venv314/bin/pytest -v tests/pytests/unit/crypt/test_creds_map_failover_invalidation.py`
  must FAIL on `44c107ff951` (bug present).
- The same command must PASS on the commit that adds the two-line
  change to `salt/minion.py`.
- Primary WILL explicitly verify this (fail, apply fix, pass) before
  committing. See Task #3.

## 9. Changelog / cross-link

- Changelog entry: `changelog/70XXX.fixed.md` — "Force fresh
  authentication on failover reconnect so the minion does not reuse
  a stale `creds_map` entry when the master-cluster AES key has
  rotated since the last connect." Filename-numeric per
  [[feedback_changelog_numeric_id]]; number assigned at commit time.
- Commit message (imperative): `Invalidate AsyncAuth.creds_map on
  failover reconnect` with body explaining the mechanism (step-by-
  step as in §2) and referencing this design doc.
- No public issue reference yet (per [[feedback_issue_filing_discipline]]
  and [[feedback_no_prs_commit_local]] — local commit, no PR).
