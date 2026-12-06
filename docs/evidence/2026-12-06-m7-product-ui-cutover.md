# Milestone M7 Evidence: 1:1 Product UI Cutover (Developer Cockpit Studio)

Date: 2026-12-06. Verifies Milestone `M7` (`K-12`, C8 authoritative observation UI,
clean-slate 6-layer UI DSM, 100% legacy v3 UI delete gate, and Control-Plane
admission/event/approval UI seams).

## 1. Delivered Scope & Architecture

### Backend Control-Plane UI Seams (9x9 Lower-Triangular DSM Preserved)
- `GET /api/admissions` (`platform/src/lumora/api/admissions.py`): lists caller-authorized
  (plus subscription-owner-observable `svc:*`) admissions with authoritative durable
  `ExecutionLifecycleRecord` status (`AdmissionStore.claim_launch` / `finish_launch` /
  `list_launch_states` in `InMemoryAdmissionStore` + `MongoAdmissionStore` `v4_execution_launches`),
  sanitized error diagnostics (`lumora/admissions/diagnostics.py`), and leaf-scope micro-USD
  `AdmissionBudgetSummaryHttp`.
- `POST /api/admissions/{execution_id}/execute`: validates JSON object `input_data` before
  claiming launch (`422` on scalars), computes trusted server-side initial budget reservations
  (no caller-controlled estimates), supports both blocking (`wait=true`) and non-blocking
  (`wait=false` via `AdmittedExecutionRunner.launch_local`) dispatch, and wires local
  `Mediation.FULL` operations to durable `GatewayLocalApprovalHandler` (`local_approval.py`)
  bound to exact `(call_key, attempt, operation_key)`.
- `GET /api/admissions/{execution_id}/approvals` & `POST .../approvals/{approval_id}/resolve`:
  projects unanswered approvals on inactive/revoked/completed attempts as `"expired"`, carries
  attempt-scoped `token_id` end-to-end, atomically verifies active attempt fencing on resolve,
  and fails closed (`409`) on ambiguous `approval_id` without `token_id`.
- `GET /api/executions/{execution_id}/events` (`platform/src/lumora/api/programs.py`):
  authorizes observers via `AdmitExecution.get_observable_record` (including subscription-owner
  read-only observation via `SubscriptionPrincipalAuthorizer.can_observe`) and serves real
  cursor-addressable `DELTA`/`LATEST`/`DURABLE` recorded events with explicit ring-eviction
  `gap_detected` + `base_cursor` semantics.

### Clean-Slate 6-Layer UI DSM (`ui/client/src/`)
- Upgraded `@xyflow/react@12.12.1` and `zod@4.6.7`, pruned ~50 legacy npm packages, and purged
  100% of legacy v3 UI code (`ui/tests/architecture.test.ts` enforces 6-layer lower-triangular
  UI DSM, zero `fetch`/`axios` outside `adapters/`, zero `any`/`@ts-ignore`, zero legacy symbols,
  zero dead modules, and `<= 400` lines per `.ts`/`.tsx` file).
- Single-surface dark-first Studio: thin icon rail (`Studio`, `Action Inbox`, `Library`,
  `Triggers`), `Design | JSON Draft | Live Run` canvas, clickable `MatchRoute`/`RuleRoute`
  bounded-loop edges with target-preserving route conversions, inline `+ Add Step` picker,
  SDK-faithful `Ref[P]` / `ProgramSlot[C]` (`x-lumora-slot.kind === "program"`) / secret
  (`secret: true`, `writeOnly`, `format: "password"`, `x-lumora-secret`, nested `[redacted]`)
  schema forms, immutable pinned-revision Live Run graphs, real C8 event stream + serialized
  resync, lossless BigInt budget validation & exact 6-decimal micro-USD display, explicit 401
  `AuthGate` + visible read-error banners, paginated Action Inbox with schema-driven review
  responses & stable per-revision submission keys, and `Cmd+K` palette.

## 2. Automated Verification Commands & Results

- Backend mechanical gate: `./scripts/v4_gate.sh` — **PASS** (strict `ruff` + 27/27
  architecture, DSM, hexagonal, doc line-budget & anti-slop AST invariants;
  `v4_ratchet_baseline.json == {}`, `LEGACY_DSM_ALLOWLIST == 0`; `api/admissions.py`
  at `450` lines, within the `<= 450` module budget).
- Backend pytest (`platform/tests/{admissions,executions,programs,budgets,operations,policy,resources,connections,sdk,catalog}` + `platform/tests/integration/admissions/test_admissions_ui_endpoints.py`):
  **146/146 PASS** (including cross-runner durable launch claim conflict, scalar input `422`
  before claim, zero budget cap fail-closed rejection, local approval taint redaction,
  sanitized error diagnostics, attempt-scoped `token_id` approval resolution & ambiguity `409`
  & inactive expiry, read-only subscription owner denied approval resolution (`403`), real
  `wait=false` live waiting mediated approval + real `DELTA` event streaming, eviction gap
  detection, and subscription-owner `svc:*` observation).
- UI static, architecture, unit & contract gates (`ui/`):
  - `pnpm run typecheck` (`tsc --noEmit`) — **PASS** (0 errors).
  - `pnpm run test:unit` (`vitest run`: `tests/architecture.test.ts` 5/5 + `tests/domain.test.ts` 6/6) — **PASS** (11/11).
  - `node tests/run-api-contracts.mjs contracts` — **PASS** (13 typed v4 `ControlPlaneClient` contracts).
  - `pnpm run build` (`vite build`) — **PASS**.
- Live Headless Chrome E2E (`pnpm run test:e2e`, `ui/tests/e2e/studio-e2e.mjs` against rebuilt
  `ui/build/` over live FastAPI Control Plane — zero fake approval seeding):
  - **Journey 1:** Schema-driven Resource + `Ref[P]` picker + inline `.probe()` (`11ms`) — **PASS**.
  - **Journey 2:** OAuth 3LO Connect (`CONNECTED`) — **PASS**.
  - **Journey 3:** `lumora.graph@1` `CallStep`, `ShapeRule` inspector, JSON Draft sync, `RuleRoute` bounded-loop arc, Publish `@r1`, Drift detection & Republish `@r2` — **PASS**.
  - **Journey 4a:** Real waiting `Mediation.FULL` op launched via Studio `Run` (`wait=false`) -> pauses with `HOLD $0.0010` + real `op.delta` `DELTA` frame -> approved live in Inspector (with `token_id`) -> resumes live, records `$0.0015` spend, emits `op.completed` `DURABLE` frame — **PASS**.
  - **Journey 4b:** Historical `@r2` Live Run renders immutable pinned `@r2` graph after draft is edited with a new `echo_2` step (`echo_2` absent in Live Run) — **PASS**.
  - **Journey 5:** Action Inbox exact-subject Human Review approval (`expected_revision` OCC) — **PASS**.
  - **Journey 6:** Cron Subscription under `svc:alice:trigger` + Test Dispatch observed live by owner (`Pinned @r2` + `svc:alice:*` + `BudgetHud`, 0 errors) — **PASS**.
  - **Journey 7:** `Cmd+K` Command Palette + 0 uncaught browser page errors — **PASS**.

## 3. Adversarial Review Gate (Astra 6.2 High, Max 2 Passes)

- **Pass 1 (`CHANGES_REQUESTED`):** Identified 15 `BLOCKING` findings (in-memory launch claims &
  occurrence-guessed status, blocking Studio launch without live approval handler, non-attempt-scoped
  approval resolution & inactive-attempt pending leak, synthetic event frames & unserialized resync,
  mutable draft rendered in Live Run, subscription owner denied observing `svc:*` test dispatch,
  caller-controlled zero budget estimates, lossy budget integer input / `$0.0000` 1-micro-USD display /
  `scopes[0]` selection, `max_dispatches: 0` & scalar execute input mismatch, SDK `x-lumora-slot.kind`
  & `secret: true` schema mismatch & unredacted post-update editor, 401/read-error coerced to empty
  workspace, truncated inbox queries & non-schema review responses, invalid JSON Draft publishable &
  unreadable draft overwritten, Direct route round-trip deletion, raw coordinator exception text leaked)
  plus 3 non-blocking hygiene items (`admissions.py` 479 lines, unused `shortUuid`, `boundary_only`).
- **Pass 1 Remediation:** All 15 `BLOCKING` findings and all 3 non-blocking observations fixed at
  their root abstractions and verified across backend gate, 145 pytest tests, 11 UI unit/DSM tests,
  13 HTTP contracts, and upgraded 7-journey live Chrome E2E.
- **Pass 2 (`CHANGES_REQUESTED`, final of max 2 review passes) & Post-Pass-2 Root Remediation:**
  Astra 6.2 High verified all automated suites passing and identified 11 remaining subtle
  production defects (+ 1 non-blocking `admissions.py` line-count correction), all of which
  were fixed at their root abstractions and re-verified across every gate:
  1. **Read-only observation vs approval authority:** `POST /api/admissions/{id}/approvals/{apr}/resolve`
     reverted to `admissions.get_record` (principal-only); subscription owners retain strictly
     read-only observation.
  2. **Approval resolution races:** `AttemptStateStore.resolve_approval(..., require_active=True)`
     atomically fences inactive attempts inside the store lock / MongoDB `attempt_active`
     single-document predicate, and idempotent retries verify/re-publish missing `ApprovalFrame`s.
  3. **Multi-approval local sessions & deadline clamping:** `GatewayLocalApprovalHandler` uses
     per-request sub-keys (`{call_key}:apr:{seq}`), `mark_terminal=False`, and canonical
     `clamp_token_exp_epoch_seconds` strictly clamped to execution deadline.
  4. **Local approval taint scrubbing & occurrence error sanitization:** `LocalApprovalPort`
     scrubs requests through `TaintRedactor` before invoking handlers; `LocalProgramRuntime`
     replaces arbitrary non-domain exception text in `StepOccurrence.error_message`.
  5. **Zero budget cap fail-closed:** `AdmittedExecutionRunner._resolve_budget_estimates`
     reserves at least `1` unit whenever a cost or token cap is declared so a `0` cap fails closed.
  6. **Graceful production shutdown:** `bootstrap/platform.py` registers
     `resources.push_async_callback(dp7.execution_runner.close)` and wires
     `event_lookup=occurrence_registry.lookup_events`.
  7. **Remote C8 events & separate cursors:** `AttemptStateStore.list_events_for_execution`
     surfaces remote gateway events through `/api/executions/{id}/events`, and
     `ExecutionStreamSnapshot` keeps `cursor` (events) strictly separate from `occurrenceCursor`.
  8. **Child Live Run drill-down:** `CallStepNode` passes exact `stepUid`; `StudioView` &
     `useLiveExecution` resolve inline child graphs, pinned child revisions, and root admission
     fallback for local child executions (`root:call_key`).
  9. **Strict unreadable-draft & Live Run isolation:** `StudioView` clears `graph` to `null`
     on unreadable drafts (never retaining prior program's graph), disables Design mutations on
     invalid JSON, and locks `EdgeRouteInspector` read-only in Live Run.
  10. **Unbounded Action Inbox & explicit 503 reporting:** `GET /api/admissions` supports
      `offset` pagination; `StudioShell` paginates all reviews and admissions without cutoffs
      and surfaces unavailable `reviews` (`503`) explicitly in `InboxView`.
  11. **Fail-closed Budget HUD:** `useLiveExecution` tracks `budgetError` explicitly; `BudgetHud`
      selects only the admission's named scope (`scope_ids[0]`) and renders `Budget unavailable`
      instead of fake `$0.0000` on read failures or missing scopes.
