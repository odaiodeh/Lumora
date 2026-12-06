# M5 Evidence: Admission, `My Connections` & `ExecutionBudget` (`DP7`)

Snapshot: 2026-12-06. Verifies Milestone **M5** (`DP7`: `lumora.connections`, `lumora.budgets`,
`lumora.admissions`) against frozen `ADR-0001..0003` (`K-08`, `S-01..S-06`, `B-01..B-05`) and
`AGENTS.md` architecture/taste invariants.

## Architectural & DSM Verification

- **Strict Lower-Triangular 9x9 DSM:** `lumora.connections` (DP7a) and `lumora.budgets` (DP7b)
  have **zero** imports between them; `lumora.admissions` (DP7c) depends strictly downward;
  `lumora.sdk` has zero `lumora.*` or vendor SDK imports (`ConnectionTokenPort` added as pure
  `@host_port("lumora.host.connection_tokens@1", lifetime=HostLifetime.ATTEMPT)`).
- **Zero Ratchet / Zero Legacy:** `v4_ratchet_baseline.json == {}`, `LEGACY_DSM_ALLOWLIST == 0`.
- **M5 Delete Gate:** Removed `lumora/services/access/admission.py` (locked in
  `FORBIDDEN_MODULE_PREFIXES` alongside `WorkflowAccessService` in `FORBIDDEN_SYMBOLS`), removed
  `lumora/bootstrap/workflow_access.py`, `lumora/services/access/consent.py`, and dead v3
  workflow-access catalog tests.

## Delivered Modules & Key Invariants

- **`lumora.connections` (`DP7a`, `S-03`, `S-04`, `S-06`):**
  - `OAuthAppRegistry`, `ConnectionService` (PKCE S256 3LO, owner/tenant/expiry atomic state
    consumption, CAS `reauthorize` pinned on `expected_grant_version`), `CredentialBroker`
    (Control-Plane-only Fernet-sealed `refresh_token`, Redis distributed single-flight lock,
    atomic pre-IdP `pending_refresh` ownership + commit grace, CAS `rotation_generation` +
    `fencing_token` fencing so stale `invalid_grant` never poisons a fresh or reauthorized grant,
    non-retryable `NEEDS_REAUTH` with canonical `"oauth_invalid_grant"` error code, post-refresh
    `required_scopes` check), `ScopedConnectionTokenPort` pinned by `resource_id`, policy-denied
    `remote_execution=True` until M6.
  - `JiraOAuthAuthResource` (`auth.jira_oauth@1`) enforcing canonical `https://api.atlassian.com`
    origin + `cloud_id` path containment (rejecting dot-segment traversal) and `OWNER`/`CALLER`
    modes.
  - Adapters: `MongoOAuthAppStore`, `MongoOAuthStateStore` (BSON TTL index on `expires_at`),
    `MongoConnectionStore`, `RedisSingleFlightLock`, `HttpxOAuthTokenClient` (secret-safe error
    translation), `/api/connections/*` router.
- **`lumora.budgets` (`DP7b`, `B-01..B-05`):**
  - Exact integer micro-USD (`StrictInt`, zero floats/booleans) `BudgetLedger` (`InMemoryBudgetLedger`,
    single-document atomic `MongoBudgetLedger`), monotonic ancestor scope chains with unbroken
    lineage validation, atomic 3-phase `reserve -> top_up -> settle` keyed by
    `(execution_id, call_key, attempt)` with collision-resistant SHA-256 top-up storage keys and
    versioned CAS, conservative `HELD_OUTCOME_UNKNOWN` holds, per-dimension cost/token
    `SettlementReceipt` reconciliation, `FAIL_FAST` sibling task cancellation via shared
    `ScopeCancellationController`, `GRACEFUL` typed `BudgetExceededError` propagation, and
    inherited absolute workflow-time deadlines with host-local `MonotonicDeadlineTracker`.
  - Downward `ExecutionBudgetHook` Protocol wired across `LocalProgramRuntime`,
    `RunEngineProgramRuntime` (per-attempt RE-10 reserve/settle/reconcile/bounded-retry + child
    context propagation), and `plugins/agents/plugin.py` pre-turn funding.
- **`lumora.admissions` (`DP7c`, `K-08`):**
  - `AdmitExecution` writing tamper-evident `AdmissionRecord` (`record_digest` verified on every
    store read), authoritative parent `AdmissionRecord` derivation (unbounded root scope for
    budgeted children of unbudgeted roots), recomputed semantic manifest digest + fail-closed
    `detect_revision_drift` + recursive child `SANDBOXED` containment, crash-resumable
    admission-first ordering with deterministic IDs.
  - Canonical `AdmittedExecutionRunner` wired into `compose_v4_dp7` / `compose_platform`
    enforcing execution-time revision integrity, host placement containment, structural
    `WorkLimits`, duplicate-launch fencing, and live-verified `ScopedConnectionTokenPort`.
  - `/api/admissions` and `/api/budgets` routers (`POST /api/budgets/{root}/reconcile` restricted
    to authorized `HumanPrincipal` operators via `MongoAdministratorDirectory` /
    `AdministratorPolicy`, fail-closed 403/401).

## Verification Commands & Results

- `./scripts/v4_gate.sh`: **PASSED** (`ruff` strict + 26/26 architecture, DSM, hexagonal &
  anti-slop AST invariants).
- Pure M5 unit suites (`pytest.mark.unit`, zero infra SDKs): **21/21 passed**
  (`platform/tests/{connections,budgets,admissions}/`).
- Real MongoDB (`127.0.0.1:27017`) + Redis (`127.0.0.1:6379`) + FastAPI ASGI M5 integration
  suites: **8/8 passed** (`platform/tests/integration/{connections,budgets,admissions}/`),
  including concurrent 12-caller Redis single-flight refresh, stale-refresher MongoDB CAS fencing,
  24-branch parallel MongoDB `map` budget contention race, monotonic `$max` overrun tracking,
  dotted top-up replay idempotency, real `MongoWorkBudgets` root/child/grandchild depth enforcement,
  operator-only `OUTCOME_UNKNOWN` hold reconciliation, `compose_platform` session auth startup,
  and zero canary secret leakage across MongoDB documents, API responses, outputs, and events.
- Full v4 test suite (`architecture`, `sdk`, `catalog`, `resources`, `operations`, `programs`,
  `connections`, `budgets`, `admissions`, and `integration/{connections,budgets,admissions,operations,programs}`
  including Temporal replay): **161/161 passed**.

## Real vs. Simulated Scope & Remaining Boundaries

- **Real:** MongoDB 7 (`v4_oauth_apps`, `v4_oauth_states`, `v4_connections`, `v4_execution_budgets`,
  `v4_admissions`, `execution_work_budgets`), Redis distributed single-flight lock, FastAPI ASGI
  routers, Fernet encryption, Run Engine + Temporal replay.
- **Simulated:** External Atlassian/OAuth 2.0 IdP token endpoints (`FakeOAuthTokenClient` and
  `httpx.MockTransport`).
- **Deferred by design to M6:** Remote Connection execution (`remote_execution=True` fails closed
  with `RemoteConnectionPolicyDeniedError` / HTTP 403 until M6 Zero-Vault `AttemptGateway` +
  `RE-09` Egress Auth Proxy).

## Adversarial Review Gate (Astra 6.2 High, Read-Only, 2 Passes)

- **Pass 1:** Identified 19 blocking + 2 non-blocking issues across execution launcher authority,
  parent admission derivation, persisted record integrity, operator-only budget reconciliation,
  Jira URL origin guard, atomic `pending_refresh`, secret-safe IdP error codes, `resource_id`
  grant pinning, OAuth state/reauth CAS, recursive sandbox containment, crash-resumable ordering,
  usage cap enforcement, reservation cleanup, immutable replay maps, `FAIL_FAST` sibling
  cancellation, monotonic deadlines, per-dimension receipts, unified attempt tainting, and
  `SessionAuthenticator` bootstrap wiring. All 19 + 2 remediated at root abstractions.
- **Pass 2:** Audited every Pass 1 fix and surfaced 12 cross-boundary hardening items (canonical
  Jira path normalization, authoritative resource-bound port, `pending_refresh` commit grace,
  authoritative `MongoAdministratorDirectory` wiring, unbounded root scope for budgeted children
  of unbudgeted roots, agent pre-turn funding & typed exhaustion, post-reserve deadline release,
  hashed Mongo top-up keys, strict unknown-dimension reconciliation + versioned CAS, reconcile
  redactor preservation, execution-time launcher verification/placement/`WorkLimits`/duplicate
  claim guard, and per-attempt Run Engine RE-10 budget accounting + child context propagation)
  plus 2 non-blocking items (`409` mapping for `ConnectionGrantMismatchError`, real 2-branch
  sibling cancellation test). All remediated and verified with `./scripts/v4_gate.sh` and full
  408-test suite.
