# Salt Zero roadmap

Experimental. The first release must replace Salt in the maintainer's entire home lab without requiring formula or pillar rewrites. See AGENTS.md for contributor rules.

## Ranking

Impact (I): 1 cosmetic, 2 convenience, 3 useful capability, 4 major operator or maintenance benefit, 5 foundational or release-critical.
Effort (E): 1 small isolated change, 2 bounded implementation, 3 multiple components, 4 major subsystem, 5 architectural migration.
Score = I / E. Select the highest-scoring ready task; dependencies, security fixes and release blockers override score. Estimates are relative, not dates. Split large tasks into testable PRs. All tasks are TODO unless evidence establishes otherwise. Record linked PRs and test results when closing tasks.

## Ranked backlog

| ID | Task | I | E | Score | Depends on | Acceptance criterion |
|---|---|---:|---:|---:|---|---|
| Z00 | POP import and licensing | 5 | 1 | 5.00 | — | ext/pop ordinary tracked source, source SHA recorded, Apache-2.0 licensing confirmed by rights holders, third-party notices preserved |
| Z01 | Inventory fork and required behavior | 5 | 1 | 5.00 | — | Document dependencies, subsystems, test commands, target platforms and sanitized formula/extension requirements |
| Z02 | Local Git formula roots | 4 | 1 | 4.00 | Z01 | Local checkouts serve existing formulas/pillar without GitFS; revisions pinned |
| Z03 | uv development environment | 5 | 2 | 2.50 | Z01 | Clean checkout installs and runs tests; lock dependencies; verify latest stable Python and ARM support |
| Z04 | Isolated Salt reference harness | 5 | 2 | 2.50 | Z03 | Disposable authenticated master/minions; ping, state, failure, dry run and idempotence tests in CI |
| Z05 | Zalt package and Typer CLI | 5 | 2 | 2.50 | Z03,Z04 | Separate entry point/runtime paths; ping/highstate forwarding, structured output, exit codes and reserved-target escape |
| Z06 | Configuration and service CLI | 4 | 2 | 2.00 | Z05 | Schema-aware get/set/list/validate, secret masking, idempotent master/minion install/start/stop/status/uninstall |
| Z07 | POP characterization and integration | 4 | 2 | 2.00 | Z00,Z03 | Existing POP tests run; inspect hub/loader/contracts; local package integrates through uv |
| Z08 | Default `jinja\|yte` renderer (aio-yte) | 4 | 2 | 2.00 | Z03,Z04 | Run Jinja text preprocessing then aio-yte structured YAML rendering; verify intermediate data types; test native YTE, mixed templates, existing `jinja\|yaml` formulas, renderer overrides and salt:// behavior before changing the default |
| Z09 | Structured event and audit schema | 4 | 2 | 2.00 | Z04,Z05 | Versioned events with severity, actor, target, correlation, outcome; redaction and authorization tested |
| Z10 | Compatibility comparison suite | 5 | 3 | 1.67 | Z04,Z05 | Independent equivalent fixtures compare normalized results, final state, requisites and failures |
| Z11 | CRUD+List resource contract | 5 | 3 | 1.67 | Z07,Z10 | Typed create/get/update/delete/list, stable resource ID, normalized output, explicit errors, dry-run contract |
| Z12 | Generic reconciliation | 5 | 3 | 1.67 | Z11 | present/absent/describe; no mutation during dry run; idempotence and failure propagation |
| Z13 | Agent notification adapter | 3 | 2 | 1.50 | Z09 | Hermes/OpenClaw receives critical events, deduplicates alerts, reports evidence without mutation |
| Z14 | OS-specific grain packages | 4 | 3 | 1.33 | Z07,Z10 | grain-linux/grain-deb derived from authorized Idem work; platform selection and legacy grain parity |
| Z15 | Externalize stock execution/state modules | 5 | 4 | 1.25 | Z10,Z12 | Required providers moved into extensions; legacy states resolved through adapters; no required formula regressions |
| Z16 | Simplify POP hub and replace injected dunders | 5 | 4 | 1.25 | Z07,Z10,Z11 | Native hub interface, explicit contracts, isolated legacy loader; concurrency isolation tested |
| Z17 | Async master/minion runtime | 5 | 4 | 1.25 | Z10,Z16 | Native asyncio, uvloop where supported; authenticated request/reply, cancellation, bounded concurrency and reconnect tests |
| Z18 | Async event delivery | 5 | 4 | 1.25 | Z09,Z17 | Authorized subscriptions, backpressure, delivery semantics, replay and slow-consumer tests; transport decision documented |
| Z19 | Remove obsolete topology and environments | 4 | 4 | 1.00 | Z02,Z10,Z15 | Remove syndics/multi-master/GitFS/saltenvs after required behavior certified; accept legacy base configuration |
| Z20 | Secure dynamic extension provisioning | 4 | 4 | 1.00 | Z14,Z16,Z17 | Select platform-specific dependencies, pin/verify artifacts, isolate environments, support rollback |
| Z21 | Docker resources and managed endpoints | 3 | 3 | 1.00 | Z12,Z17 | Discover containers, expose authorized addressable endpoints and manage lifecycle via contracts |
| Z22 | Tailscale resource extension | 3 | 3 | 1.00 | Z12 | CRUD/list against mocked or dedicated test tailnet; no production credentials |
| Z23 | Resource inventory, drift and health | 4 | 4 | 1.00 | Z12,Z14,Z18 | Desired/actual state, service status, package updates, timestamps, stale data and evidence |
| Z24 | Repository maintenance automation | 3 | 3 | 1.00 | Z04 | Dedicated agent identity, dependency/CI monitoring, issues and PRs; no self-merge or production deployments |
| Z25 | Migration and rollback | 5 | 5 | 1.00 | Z15,Z17,Z19,Z20 | Existing config, keys and formulas migrate safely; separate runtime paths, coexistence and rollback tested |
| Z26 | Whole-lab beta certification | 5 | 5 | 1.00 | Z18,Z23,Z25 | Maintainer-approved beta and home-lab parity; no dependency on installed Salt; release evidence |
| Z27 | Open-source dashboard foundation | 3 | 4 | 0.75 | Z09,Z23 | Evaluate existing dashboard bases; show minions, expected services, drift, updates, jobs and agent audit |
| Z28 | AI-assisted provisioning and remediation plans | 3 | 4 | 0.75 | Z13,Z18,Z23 | Agent can investigate, preview and propose changes; explicit authorization and audit for mutations |
| Z29 | Cython/Rust optimization experiments | 2 | 5 | 0.40 | Z16,Z17 | Profiling identifies bottleneck; benchmark candidate and preserve Python extension compatibility; adopt only with measurable benefit |

## Release gates

- Foundation: Z00–Z05 as applicable; CI provides reproducible baseline.
- Core: resource contracts, generic states, POP integration, compatibility and async runtime certified.
- Operations: event/audit interfaces, provisioning, inventory, migration and rollback verified.
- First release: Z26 passes; maintainer authorizes production use. Dashboard, autonomous maintenance and language experiments do not block the first release unless the maintainer changes scope.

## Scope decisions

Apache-2.0 is the intended project license. Existing third-party rights and notices must be honored; do not assume a license change is valid for code not owned by the maintainer.

Python-first, with optional measured Cython/Rust experiments. Do not replace secure transport or cryptography without a reviewed design. Preserve compatibility via adapters rather than requiring all legacy extensions to adopt native contracts. Keep operational secrets and real infrastructure details outside this public repository.

AI agents should observe and alert first. Every mutation must be authorized, deterministic and auditable. Production changes are outside contributor authority.

## Phase 1 evidence

See [the reduction report](docs/reduction-report.md) and
[capability manifest](docs/capabilities.md). These items remain open.

- Z00 verified 281 ordinary POP files and the former gitlink revision. Rights and notices still need confirmation.
- Z01 recorded the reference and static inventory in 0a02131e34. Dynamic extension coverage remains incomplete.
- Z04 replaced the upstream matrix in fea1af3fac. The reference source and reduced wheel passed the representative Debian harness. Hosted CI and locked tooling remain unverified.
- Z15 pruned providers in 2b5548316d and separated bundled compatibility paths in 628a09b453. Independent packages and full formula replay are pending.
- Z02 and Z19 restricted roots and topology in e5d6b232f4, c686ee7dd1 and 4349577d4a. Local base highstate passed. Checkout pinning, remaining environment logic and whole-lab parity are open.
