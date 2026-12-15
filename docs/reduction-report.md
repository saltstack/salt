# Phase 1 reduction

Experimental branch `feat/initial-reduction`. Reference
`c9d3750e5afbbddb29365e0d9daefdb54601469f`. Runtime checkpoint
`4349577d4a`. The representative Debian gate passed. Whole-lab parity and
migration safety remain open. No production rendering, jobs, service changes,
deployment or merge.

## Footprint

| Measure | Reference | Reduced | Reduction |
|---|---:|---:|---:|
| Tracked files including this report | 6,349 | 760 | 88.03% |
| All Python lines | 1,170,059 | 288,620 | 75.33% |
| Files in salt/ | 1,047 | 458 | 56.26% |
| Python lines in salt/ | 553,745 | 279,657 | 49.50% |
| Execution modules | 265 | 88 | 66.79% |
| States | 127 | 35 | 72.44% |
| Execution and state implementations combined | 392 | 123 | 68.62% |
| Grains | 12 | 9 | 25.00% |
| Utilities | 192 | 131 | 31.77% |
| Other plugin implementations | 193 | 73 | 62.18% |
| Regular files under tests/ | 2,452 | 2 | 99.92% |
| Test tree lines including fixtures | 612,138 | 227 | 99.96% |
| Test Python lines | 585,374 | 214 | 99.96% |
| Active GitHub workflow files | 31 | 1 | 96.77% |
| Declared runtime dependency names | 59 | 36 | 38.98% |
| Separate test and development requirements | 19 | 0 | 100% |

Run `python3 docs/measure.py` on a clean checkout. For the reference use
the same script from outside the reference checkout. Counts use tracked
paths and physical lines including comments, blank lines and docstrings.
Symlinks count only toward total files. Plugin counts exclude package
initializers and count Python files rather than virtual names. The script
lists other plugin directories and folds compatibility paths back into
their original categories. POP is included in total Python, outside tests/.
Requirements count unique names across markers in base, crypto, zeromq,
pytest and build inputs. Build-system requirements are separate.

| Python subsystem | Reference lines | Reduced lines |
|---|---:|---:|
| Execution | 210,251 | 90,249 |
| States | 66,868 | 36,800 |
| Grains | 4,443 | 3,587 |
| Utilities | 100,068 | 67,512 |
| Other plugin directories | 49,110 | 18,766 |
| Top-level runtime | 30,837 | 27,453 |
| Client | 15,867 | 3,597 |
| Channel | 7,527 | 2,727 |
| Transport | 7,035 | 6,259 |
| Cluster and topology | 15,769 | 180 |
| Configuration | 7,382 | 5,425 |
| Loader | 3,946 | 3,773 |
| Cloud, netapi, SPM and SQLAlchemy packages | 15,070 | 0 |
| Upstream tools and pkg | 15,412 | 0 |

At the runtime checkpoint `git diff -M --name-status c9d3750e5a 4349577d4a`
shows 5,598 deletions, 125 rename matches including empty initializers, 36
modifications and eight additions. This report adds one path. Net Python
removal is 881,439 lines. The 122 provider files in compatibility account
for 126,119 surviving lines plus one line in its package initializer.
The other 153,537 Salt lines include shared runtime and migration residue.
The installed wheel's 458 Salt members total 9,647,445 uncompressed bytes.
The reference source subtree was 19,113,156 bytes. The reference harness
ran source directly, so there is no comparable installed baseline.

## Retention decisions

See [the sanitized manifest](capabilities.md) for direct calls, conditional
checkout candidates, provider relationships, extension entry points, grain
selectors and discovery limits. Static analysis covered 1,193 infrastructure
files plus 13 readable configuration files. The repository has issues disabled.

* Core keeps the master, persistent minion, key verification, PAM external
  authentication, authorization, secret masking, ZeroMQ, TCP for local IPC
  and shared channel code, cache, job returns, targeting, scheduling, mine,
  local roots, pillar isolation, Jinja and YAML, state compilation and requisites.
  Control modules include state, test, config, cp, grains, pillar, saltutil,
  sys and event. Four control states remain in salt/states.
* Compatibility holds 67 execution files, 31 states, five grains and
  19 utilities. Debian package, service, file, command, account, storage,
  networking, Git, SSH authorization and Windows providers live there.
  The original package paths extend Python's search path. The lazy loader
  adds only the four bundled directories after external and core paths.
  No provider is duplicated. Direct imports and raw loading are tested.
* Retained Windows and Chocolatey by maintainer request. Windows package
  and service calls need task, Chocolatey uses win_path, and WinRepo uses
  shared Git providers. Linux Homebrew loads mac_brew_pkg. SELinux enforcement
  detection protects file relabeling. The stock SELinux state was removed.
  Bundled providers remain executable trusted code, with extraction pending.
* Removed Windows providers unrelated to the inventory, most macOS and
  other OS providers, enterprise networking, public clouds, databases,
  remote fileservers, Git pillar, Salt SSH deployment, REST by maintainer
  decision, proxy and syndic daemons, Raft, peer links, replicated cache,
  failover selection, WebSocket, SSDP discovery, SPM, example integrations,
  upstream releases, platform installers, Nox, pytest plugins, packaging
  tests and the upstream documentation build. Git worktree and push
  operations, sample test functions and platform grain branches were pruned.
* Root configuration rejects non-base environments. Internal saltenv
  parameters still carry base through the state compiler, pillar and
  extension interfaces. Only local roots ship. Shared WinRepo Git code
  survives under compatibility without GitFS or GitPillar backend classes.
  No automatic repository checkout, pinning or migration was added.

The default POSIX commands retained are `salt`, `salt-call`, `salt-cp`,
`salt-key`, `salt-master`, `salt-minion` and `salt-run`. Removed entry points
are `salt-api`, `salt-cloud`, `salt-ssh`, `salt-syndic`, `salt-proxy`,
`salt-pip` and `spm`. Both metadata versions declare Python >=3.8. Original
classifiers named 3.8–3.10. Only 3.13.15 was exercised here. The metadata
floor needs independent verification. Package identity is still salt.
Never install this over a production Salt installation.

Removed direct requirements include aiohttp, apache-libcloud, cheroot,
cherrypy, contextvars, filelock, frozenlist, immutables, jaraco.context,
jaraco.functools, jaraco.text, lxml, more-itertools, multidict, the four
OpenTelemetry packages, pyasn1, pymssql, pyopenssl, virtualenv and xmltodict.
Optional telemetry hooks remain disabled without their packages. Build
is setuptools>=77. No separate Python test dependency is needed.
The build inputs still have version ranges and security floors. They are
not a lockfile. Debian is pinned by release in tests/Dockerfile.

## Verification

Local tests used a disposable Debian 13.8 arm64 filesystem with a private
mount, PID and network namespace, loopback only, temporary /tmp and /dev,
a clean environment and an unprivileged process. The filesystem archive
SHA-256 was `6bf9dd8e528e8b59aba65241842ec43567ab9ff163d6d444bb4701ece0f11093`.
The parent namespace exits after each run. The suite generates synthetic
keys, ports, roots, cache and config, terminates the daemons and waits.
The second minion tests pending-key exclusion and per-target pillar data.

Commands below use D for the temporary workspace, with the project build
inputs copied into reduced/ and the isolated suite mounted as /work/suite.py.
The namespace wrapper set up loopback, proc, scratch filesystems and chroot
before dropping privileges. The Docker commands in README.rst are the
portable CI entry point. Docker and Podman were unavailable locally and the
hosted workflow has not run.

```sh
uv venv --python 3.13 "$D/env"
uv pip install --python "$D/env/bin/python" -r requirements/zeromq.txt setuptools wheel
sudo -n unshare --net --mount --pid --fork --kill-child --mount-proc /bin/bash "$D/isolated"
uv build --wheel --no-build-isolation --python "$D/env/bin/python" --out-dir "$D/installed" "$D/reduced"
uv pip install --python "$D/env/bin/python" --target "$D/packages" "$D"/installed/*.whl
uv build --python "$D/env/bin/python" --out-dir "$D/dist" "$D/reduced"
uv build --no-build-isolation --python "$D/env/bin/python" --out-dir "$D/final" "$D/reduced"
ruff check --no-cache --select F821 salt
ruff check --no-cache tests docs
python3 docs/measure.py
git diff --check c9d3750e5a
```

* The first two commands used the reference tree. Early harness runs
  exposed client creation before key readiness and default pillar masking.
  Waiting for the client key and checking both masked and explicitly
  unmasked synthetic responses resolved those failures.
* The reference and subsequent daemon, topology, compatibility wheel and
  final pruning checkpoints exited zero. A pending minion received no
  wildcard ping result. Both accepted minions answered. The pillar marker
  rendered only for its assigned minion. Debian base-files was already
  installed, pkg ran before file, dry run proposed creation without writing,
  apply transferred and rendered the file, repeat returned no changes,
  and a deliberately failing state blocked its dependent file. The expected
  failure logs an error. These are semantic assertions on independent
  fixtures, not a full differential comparison.
* The expanded wheel suite also checked invalid topology, roots and
  fileserver settings, aptpkg selection, direct compatibility imports,
  pkg_resource raw loading and a synthetic extension using __virtual__,
  __func_alias__ and __salt__. No reference source was on its import path.
  The clean resolution installed 37 packages including Salt. Rebuilt wheels
  were installed with --no-deps --reinstall into that target. Both sdist
  and wheel builds passed. Moving the license-files field to project metadata
  removed a setuptools deprecation. All 458 final package members matched
  the tested wheel byte for byte.
* Ruff 0.17.7 passed the two scopes above. Full upstream lint and test
  matrices were retired. The repeated AST import and literal dunder audit
  left optional generated salt._syspaths and runner mine calling salt.execute,
  which exists in runners/salt.py. Computed names remain outside this proof.

## Gaps and next reductions

1. Replay sanitized examples of actual top selection, generated names,
   custom resources, PAM authorization, scheduled mine, WinRepo and Windows
   branches. No PAM login, Windows host, package mutation, real extension,
   service manager or live tailnet was exercised. Resolve the missing extension
   providers listed in the manifest before further provider cuts.
2. Trace file, cmd, package, service, Git and network functions on those fixtures.
   Conditional logic remains inside shared providers. Trim the unused portions
   after confirming alias, requisite and internal callers. Separate remaining
   platform helpers and WinRepo's Git implementation.
3. Remove residual topology flags, disabled tracing hooks, legacy resource
   dispatch and environment merging as their callers are characterized.
   Root constraints do not prove removal of every multi-environment path.
   Test reconnect, denied credentials, shutdown under load, rollback, and
   independently initialized whole-lab parity before certification.
4. POP remains untouched. All 281 paths are ordinary files. The former
   gitlink at 2fbac0d554 recorded 23cc8b2ddaaecabe4cb9ddfa882e8df010957f84
   before the import at 93b675de54. Apache-2.0 is intended and POP metadata
   has an Apache classifier. A classifier cannot establish rights. Confirm
   the imported content against the source and resolve third-party notices
   and rights-holder authorization before integration.

Rollback is local. Return to the reference revision in a separate checkout
or revert the focused commits in reverse order. No installed services or
configuration require rollback.
