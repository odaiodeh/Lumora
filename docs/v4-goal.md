# Lumora v4-Final Execution Goal

Complete Lumora’s v4-Final unified Program platform through strictly lower-triangular, verified product milestones. Deliver a composable, zero-vault ADLC platform while preserving MIT Axiomatic Design (strictly lower-triangular FR x DP matrix), SOLID principles, hexagonal architecture, clear ownership, and clean, minimal code with zero backward-compatibility shims, zero legacy code, and zero dead code.

Repository:
 `/Users/odaiodeh/IdeaProjects/lumora`

The platform must let users configure typed Resources and Operations, compose visual and Python Programs, connect OAuth/API credentials once, execute safely in isolated environments under hierarchical cost and work budgets, intervene through durable human review, and inspect verified outcomes through one 1:1 UI.

## 1. RECONCILE SOURCE, FROZEN ADRS, AND EVIDENCE

Start from the actual worktree, current authorization, and existing implementation.

Read:
- `AGENTS.md` (constitutional engineering & design-taste contract)
- `docs/status.md`
- `docs/plan.md`
- `docs/architecture/adr/README.md` and accepted ADRs:
  - `docs/architecture/adr/0001-v4-program-model-and-runtime.md`
  - `docs/architecture/adr/0002-trust-connections-and-zero-vault.md`
  - `docs/architecture/adr/0003-hierarchical-execution-budgets.md`
- Relevant sections of `docs/architecture/README.md` (including Section 3: MIT Axiomatic Design Matrix)
- `.cursor/rules/v4-architecture.md` and `.cursor/rules/engineering-standards.md`
- Relevant source, tests, and focused verification evidence

Preserve unrelated work and reconcile interrupted changes before proceeding.

Earlier coordinator-programs checkpoints (C1–C7) are historical baselines within their documented snapshot scope; `docs/architecture/coordinator-programs/README.md` is superseded by ADR-0001. Do not finish C8–C10 against Program v13 or native graph lowering—deliver their observation, remote placement/cleanup, and cleanup/doc guarantees through the v4-Final milestones.

Use the current Lumora name, lowercase checkout path, and plugins namespace. Historical evidence remains tied to its original source snapshot.

## 2. ACTIVE ROADMAP: V4-FINAL MIGRATION (M0–M8)

Follow the strictly lower-triangular build and cutover sequence tracked in `docs/plan.md` (M0 Freeze & Hygiene [DONE] -> M1 SDK & Catalog [DP1||DP2] -> M2 Resources [DP3] -> M3 Operations & RE-10 [DP4] -> M4 Programs, `lumora.graph@1`, RevisionManifest & Big Delete Gate [DP5->DP6] -> M5 Admission, My Connections & ExecutionBudget [DP7] -> M6 Ingress, Policy, Zero-Vault & RE-09 [DP8->DP9] -> M7 1:1 Product UI -> M8 Remote Matrix & Release Acceptance).

Keep one active milestone step in `docs/plan.md`. Enforce three non-negotiable cutover rules:
- Clean-slate v4 build on main: legacy v3 layers (`lumora/elements/`, v3 graph/coordinator hosts, v3 plugins, legacy resource/auth/scheduling/interaction stores) were purged after M2 with full reference history preserved at git tag `v3-reference` (`git show v3-reference:<path>`).
- Keep retained v4 services (`artifacts`, `reviews`, `verification`, `sessions`, `sharing`, `identity`, `reporting`, `tracing`, `administration`, `WorkBudget`) and all v4 tests green at every milestone, and build fresh v4 conformance tests for proven product behaviors (C5/C6/C7, file/Git completion, exact-subject Human Review, ADLC journeys) as `M3`–`M8` land.
- Keep `platform/tests/architecture/v4_ratchet_baseline.json` empty (`0` forbidden legacy refs) and `LEGACY_DSM_ALLOWLIST` empty (`0` upper-triangular edges) permanently across `M3`–`M8`.

Continue beyond intermediate checkpoints until the agreed v4-Final platform and operational scope is verified (respecting the explicit escalation gates in Section 12).

## 3. ARCHITECTURAL, AXIOMATIC DESIGN, AND CODE-QUALITY REQUIREMENTS

Apply these requirements continuously throughout production Python, plugins, TypeScript/React UI, tests, and test infrastructure (following `.cursor/rules/engineering-standards.md` and `.cursor/rules/v4-architecture.md`):

Enforce MIT Axiomatic Design (Independence Axiom — Strictly Lower-Triangular Design Matrix):
- At every milestone step (M1–M8) and for EVERY new module, feature, extension, or addition, preserve the strictly lower-triangular FR1..FR9 x DP1..DP9 Design Matrix in `docs/architecture/README.md` (zero entries above the main diagonal):
  `DP1/DP2 (sdk, catalog) <- DP3 (resources) <- DP4 (operations) <- DP5 (programs) <- DP6 (programs.revisions) <- DP7 (connections || budgets, admissions) <- DP8 (admissions.subscriptions) <- DP9 (policy, executions.gateway)`.
- Never introduce an upward/upper-triangular import (`DP_i -> DP_j` where `j > i`), never couple uncoupled peers (`connections <-> budgets`), and never add circular package dependencies. Any new FR/DP or feature addition must stay uncoupled (e.g. a plugin depending only on `lumora.sdk`) or attach strictly below the diagonal.
- Keep `platform/tests/architecture/test_v4_invariants.py::test_v4_packages_obey_lower_triangular_dsm` green at every step (and prune `LEGACY_DSM_ALLOWLIST` to empty as soon as M2/M4 removes the single legacy v3 edge).

Enforce SOLID and hexagonal architecture through actual responsibilities:
- Single Responsibility, Open/Closed via plugins/contracts/ports, Liskov-substitutable implementations, narrow Role-segregated Protocols/interfaces, and Dependency Inversion (adapters always import inward).
- `lumora.sdk` owns pure plugin-facing declarations with ZERO imports from the rest of `lumora.*` or engine SDKs.
- Feature packages (`catalog`, `resources`, `operations`, `programs`, `connections`, `budgets`, `admissions`, `policy`, `executions`, `services`) own local domain values, invariants, use cases, and narrow ports.
- Adapters implement ports and isolate FastAPI, MongoDB, Redis, provider SDKs, Run Engine SDK types, and Kubernetes/OpenShell details.
- Capability plugins import ONLY from `lumora.sdk` (and `lumora.sdk.testing` in tests); allowlisted first-party bridge plugins (`human_review`, `verification`, `artifacts`, `adlc`) may additionally import narrow domain/port contracts from their owning `lumora.services.*.contracts` module.
- Composition roots in `lumora.bootstrap` select implementations and wire dependencies.
- Run Engine owns scheduling, durable coordination, invocation dispatch, recovery, cancellation, physical environment lifecycles, and only the two generic seams RE-09 (`attempt_envelope`) and RE-10 (`max_attempts` + `FailureDescriptor.dispatch_phase`).

Future-Proofing Alignment (Zero Extra M1–M8 Scope — keeps future local desktop & live steering frictionless without adding dead code):
- Storage Port Purity (M2–M6): Keep MongoDB and Redis strictly behind narrow repository/store ports with zero driver or query leakage into domain/application packages, so embedded SQLite adapters can drop in later for standalone local mode.
- Graph & Occurrence Hygiene (M4): Keep `lumora.graph@1` semantic fields cleanly separated from canvas layout metadata (for future bidirectional Code <-> Canvas round-trip), and keep step results addressable by `(step.uid#visit, call_key)` (for future fork-from-occurrence).
- Extensible `AttemptGateway` Downlink (M6): Implement the receiver-initiated downlink already required by ADR-0002 S-05 (`approvals`, `cancel`, `budget_topup`) as one cursor-resumable discriminated `ControlEnvelope` stream (`GET /internal/attempt-gateway/control?after_seq=`), exercising only M6 frames (zero unexercised steering code or SDK exports before post-M8 ADR-0004).

Write minimal, clean, readable, idiomatic, class-oriented Python (3.14+) and modular TypeScript/React:
- Prefer cohesive classes with explicit dependencies for services, builders, policies, and owned resource lifetimes; small standalone functions for pure helpers. Avoid ceremony classes, god services, and copy-pasted logic.
- Use Pydantic at configuration, API, wire, and portable-data boundaries; enums for closed policies/statuses; versioned strings (`type@1`) for extensible plugin identities decoupled from plugin release semver; strict TypeScript types and cohesive components in `ui/`.
- Keep imports at module scope; use native async I/O, `AsyncExitStack` LIFO teardown, and explicit cancellation/cleanup.
- Keep constructors and pure computation synchronous where appropriate; avoid blocking event-loop I/O, nested event loops, hidden globals/service locators, and silent fallbacks. Translate technical errors at adapter boundaries without leaking credentials or SDK internals.

Enforce Anti-Slop, Design Taste & Refactor-at-the-Root discipline (floor mechanically verified by `./scripts/v4_gate.sh` and `test_v4_invariants.py`; ceiling upheld by `AGENTS.md` + Adversarial Review Gate):
- Run `./scripts/v4_gate.sh` after EVERY implementation step AND after EVERY review-fix pass (strict `ruff` `E,F,I,UP,B,S,ASYNC,C901<=15` + all 23 DSM/hexagonal/anti-slop AST invariants).
- Keep every v4 production module `<= 450` lines, every production function/method `<= 90` lines and McCabe complexity `<= 15`, with zero `eval()`/`exec()`, zero `# noqa: S` security-lint suppressions, zero private `_...` plumbing parameters on public functions/methods, zero cross-object `_private` attribute poking, zero hidden mutable module globals/singletons, and zero unregistered/test plugins inside `platform/src/plugins/`.
- When fixing bugs or review findings, refactor at the root abstraction rather than bolting flags, nested closures, global dicts, or duplicate branches onto an existing function.
- Organize tests cohesively by feature AND separate pure unit from real-infra integration/E2E: pure unit tests (`platform/tests/<feature>/`, `pytest.mark.unit`) must have zero infra SDK imports (`pymongo`, `redis`, `runengine`, `temporalio`, `fastapi`, `httpx`); real Mongo/Redis/HTTP/Run Engine/Temporal tests belong under `platform/tests/integration/<feature>/` or `platform/tests/adapters/` (`pytest.mark.integration` / `pytest.mark.e2e`). Place each regression as a small, focused test in its owning module (`<= 600` lines/file, `<= 200` lines/function, module-scope imports only); never create catch-all `test_*_review_regressions.py` / `test_*_pass*_regressions.py` mega-files.

NON-NEGOTIABLE ANTI-DRIFT / ZERO-COMPATIBILITY / FORBIDDEN PATTERNS:
- Never extend or reintroduce `lumora.elements.*`, `lumora.services.connections.*`, `BaseElementSpec`, `ElementRegistry`, `ElementBundle`, `ResourceCategory`, `CategoryBuilders`, `$ref:` strings, union `Ref[A | B]`, `(category, rid)` keys, `SingleTool`/`McpProxyTool`, `NativeGraphStrategy`, `CustomCoordinatorStrategy`, `PreparedGraph`, `PreparedCoordinator`, `ProgramGraphState`, `AgentProgramGraphState`, `GraphElementSpec`, `ProgramState.output`, `ProgramCompiler` graph lowering, `_graph_sites`, `ConditionalRoute`/`ResultRoute`, `runengine.programs.graph.*`, `ChildContracts`, `ConfiguredInterface`, `AuthHandle`, `MongoConfigurationSecrets`, `RedisApprovalGate`, `RedisInteractionStore`, `FileWorkflowCredentials`, `MongoEventSources`, `lumora.services.scheduling.admission`, `lumora.executions.events`, `plugins/{mas,routing,actions,human_interaction,deep_agent}`, or mythical `GraphLowerer`/`LoweringRegistry` abstractions.
- Never place security flags on `@port`/`@contract`, run Python callbacks in the Control Plane for dynamic ShapeRules, import Tier-2 plugin Python in the Control Plane, persist credentials or `AttemptToken`s in Temporal history/env/params/logs, use floating-point monetary budgets, auto-retry `Effects.UNSAFE` without affirmative `PRE_DISPATCH` proof, or build backward-compatibility shims, dual wire readers, format converters, import aliases, or dead fallback paths.

## 4. CANONICAL MODEL: 7 CORE CONCEPTS + 3 PLATFORM RECORDS (ADR-0001)

Use the v4-Final public and internal terminology consistently:
- Port (`@port`, `@host_port`): pure monomorphic runtime-checkable Python Protocol for in-process dependencies (`group=` UI metadata; `extends=` subtyping; host ports injected as keyword-only ATTEMPT/WORKER params).
- Contract (`@contract`): pure JSON wire interface `Contract[I, O, E]` with optional typed live Stream Events (`DELTA | LATEST | DURABLE`), `family=` metadata, nominal `refines=`, and pure data `ContractAdapter`s.
- Resource (`@resource_type`): saved configuration providing `>=1` Ports, built bottom-up per attempt in one `AsyncExitStack` (`ATTEMPT_SHARED` default, `EDGE_ISOLATED` opt-in), supporting `.probe()`.
- Operation (`@operation_type`): single bounded, recorded worker call implementing `>=1` Contracts using `Ref[Port]` + host ports; defaults fail-closed to `Effects.UNSAFE` and `Mediation.NONE`; declares pure data `ShapeRule`s; unifies tools under `ToolSource` + `ToolSelection`.
- Program (`@coordinator_type`): durable workflow (visual `lumora.graph@1` or installed Python coordinator) implementing 1 Contract and orchestrating via `Slot[Contract]` / `ProgramSlot[Contract]` on `ProgramRuntime`.
- `Ref[Port]`: pure immutable Resource UUID (monomorphic 1-Port).
- `Slot[Contract]` / `ProgramSlot[Contract]`: durable call connector separating `OperationBinding` (placement, retries, approval) from `ProgramBinding` (pinned revision or owned inline body, `environment_imports`, no auto-retry).

Platform records:
- Revision (`RevisionManifest`): immutable 100% non-secret lockfile frozen at Publish with drift detection and 1-click republish.
- `AdmissionRecord`: immutable per-execution/trigger record capturing tenant, principal, pinned grant versions, policy digest, placement, and budget scope chain.
- `Subscription`: connects any `EventSource` (cron, webhook, stream) to a pinned `ProgramRef@rev` with explicit `run_as` ServicePrincipal and idempotency key through unified `AdmitExecution`.

Allow safe incomplete drafts; require complete validation, declarative ShapeRule resolution, and `AdmissionPolicy` checks before publication and execution.

## 5. COMPOSITION AND UNIFIED PROGRAMRUNTIME (ADR-0001)

Every Program—visual graph and installed Python coordinator alike—runs directly on ONE `ProgramRuntime` port backed by Run Engine `CoordinationOperation`s.

- `lumora.graph@1` is a built-in deterministic `@coordinator_type` with one step kind (`CallStep`), 3-scope state (`input`, `results.<step>`, `values.<chan>` with `SINGLE | APPEND | MERGE_MAP`), pure coordinator-local `MatchRoute`/`RuleRoute` (zero worker calls for routing), lexical `step.uid` write ordering, `JoinPolicy.ACTIVE`, reducible loops (clearing `results[Loop(h)]` on back-edges), Artifact Claim-Check for large values, and pure Temporal replay (no external `GraphCheckpointStore`).
- Core composition coordinators `lumora.{map,repeat,choose,wait}@1` and domain coordinators (ADLC, Human Review, Verification, `agents.loop@1`) run on the exact same `ProgramRuntime`.
- Support Operation <-> Program substitution behind `Slot[C]`, all four visual/Python parent-child pairings, pinned revisions, and owned inline bodies.
- Record external/agent decisions as Operations; replay must never silently repeat external reasoning.
- Propose or apply Run Engine changes strictly through documented generic seams (RE-09, RE-10 in `integrations/`). Never silently patch Run Engine or add graph-specific engine hooks.

## 6. PRODUCT DELIVERY AND CONFIGURABLE COMPLETION

Preserve and deliver the integrated ADLC journey through v4 Contracts and Slots:
Requirements & acceptance criteria -> versioned design -> human approval/revision -> coding-agent execution -> independent trusted checks -> bounded repair -> final exact-candidate review -> retained deliverable & evidence -> delivery/integration & validation.

Keep core Lumora independent of Git and any single definition of "work done." Distinguish deliverable contract, completion policy, and delivery outcome in the ADLC layer. Support files, patches, documents, reports, and immutable Git commits through ordinary plugins without a universal result wrapper.

Treat worker output as a candidate; bind checks and reviews to exact immutable candidate identities; retain deliverables before deleting temporary compute. Handle consequential external effects with stable intent identities, `Effects.RECONCILABLE` / `Effects.UNSAFE` semantics, and explicit reconciliation—never blindly redispatching after `OUTCOME_UNKNOWN`.

## 7. DURABLE HUMAN INTERACTION

Lumora owns reviewer authorization, response schemas, exact subject/occurrence identity, persisted decisions, expiry, supersession, reconciliation, and business outcomes. Run Engine owns durable waiting and continuation.

Compose Human Review through `ProgramSlot`/`Slot` dependencies with independent lifecycle, replacement, and authoritative receipt confirmation. Keep ADLC-specific subjects outside generic review infrastructure. Distinguish durable business review from mediated in-flight tool approvals (served via `AttemptGateway` for `Mediation.FULL` operations) and operational cancellation.

Never silently transfer approval to a changed candidate or retain an expensive worker pod solely while waiting on a human review.

## 8. TRUST, PLACEMENT, CREDENTIALS, AND HIERARCHICAL BUDGETS (ADR-0002 & ADR-0003)

Separate coordinator-host selection from Operation placement. Preserve approved profiles, named environments, explicit child imports, borrower non-deletion, and terminal/adverse cleanup guarantees.

Enforce ADR-0002:
- Fail-closed `AdmissionPolicy` seeded by `Plugin.policy_presets`; Tier-1 `TRUSTED_CODE` vs Tier-2 `UNTRUSTED_SANDBOX`.
- Auth Connectors (`HttpAuth`/`BearerAuth`) with `principal_mode = OWNER | CALLER` and My Connections OAuth 2.0 `CredentialBroker` (Control-Plane-only refresh tokens, distributed single-flight refresh, CAS rotation fencing, non-retryable `NEEDS_REAUTH`, optional Egress Auth Proxy).
- Zero-Vault isolated receivers (zero `mongo_uri`, `redis_uri`, or vault master keys), signed per-attempt `AttemptToken` delivered via RE-09 `attempt_envelope`, single `AttemptGateway`, and secret taint redaction.

Enforce ADR-0003 alongside existing structural `WorkBudget` (dispatches, children, depth):
- Control-Plane `ExecutionBudget` (`BudgetLedger`) in exact integer micro-USD with monotonic ancestor scope chains.
- Atomic 3-phase Reserve -> Execute/Top-Up -> Idempotent Settle keyed by `(execution_id, call_key, attempt)`.
- Conservative `OUTCOME_UNKNOWN` holds (released only by verified reconcile/usage receipt or audited operator decision), `FAIL_FAST` vs `GRACEFUL` modes, and inherited absolute workflow-time deadlines clamping activity timeouts and `AttemptToken.exp`.

## 9. 1:1 UNIFIED UI AND AUTHORITATIVE OBSERVATION

Evolve the React / React Flow UI into an exact 1:1 **Developer Cockpit Studio** reflection of the v4 mental model:
- **Single-surface Studio shell & transport boundary:** Clean hairline IDE layout (thin icon activity rail, edge-to-edge dot-grid spatial stage, floating minimal HUD, contextual right inspector, `Cmd+K` palette — zero card-in-card dashboard clutter), unified **Action Inbox** (Human Reviews + mediated tool approvals + drift/reauth alerts), 4-tab `Library`, `Triggers`, and a single typed `ControlPlaneClient` with configurable `baseUrl`/auth headers (desktop-ready for post-v4 packaging without hardcoded same-origin fetches).
- **4-tab Library & schema-driven pickers:** `Programs | Operations | Resources | My Connections`, with 100% schema-driven pickers (`Ref[P] -> GET /api/resources?provides=<P>`; `Slot[C]` & `CallStep -> GET /api/callables?contract=<C>`; `ProgramSlot[C] -> GET /api/callables?contract=<C>&kind=program`), including an inline `+ Add Step` canvas picker distinguishing `OP` (`Effects`/`Mediation`), `PROGRAM` (`ProgramSlot` + pinned revision), and `REVIEW` bridge callables.
- **Unified Design | JSON Draft | Live Run canvas:** Build `lumora.graph@1` flows visually with typed `CallStep` nodes and first-class clickable `MatchRoute` branch edges and `RuleRoute` conditional/bounded-loop edges (loop visit guards tied to `WorkBudget`), toggle seamlessly to two-way synced `JSON Draft`, or flip to `Live Run` on the exact same spatial graph. Includes inline Resource `.probe()` Test Connection, OAuth 3LO Connect flow, `RevisionManifest` drift badges with 1-click republish, explicit revision adoption, and owned inline controls.
- **Authoritative observation & Control-Plane UI seams:** Authorized snapshots, resumable cursors, in-place `step.uid#visit` loop/occurrence/attempt/child correlation, live `DELTA`/`LATEST`/`DURABLE` streams, inline mediated tool approvals, floating `ExecutionBudget` burn/hold/deadline HUD, and explicit gap/disconnection handling, backed by thin Control-Plane list/execute/approvals admission endpoints (`GET /api/admissions`, `POST /api/admissions/{execution_id}/execute`, `GET /api/admissions/{execution_id}/approvals`).

Keep UI semantics in application contracts; maintain accessible status labels, contrast, keyboard alternatives, and reduced-motion support. Native desktop packaging, MCP server/CLI, and live mid-run steering remain cleanly post-v4 (zero dead stubs in M7/M8).

## 10. VERIFICATION CADENCE, EXISTING TEST MIGRATION, AND ADVERSARIAL REVIEW GATE

Design tests with the same hexagonal ownership as production code:
- Run `platform/tests/architecture/test_v4_invariants.py` and `platform/tests/architecture/test_boundaries.py` (layering, lower-triangular DSM import graph, SDK purity, forbidden-symbol ratchet, doc line/link budgets, ASCII width) continuously.
- Run focused unit/domain/application/adapter/contract tests per step (including LIFO teardown, ShapeRules, OAuth refresh concurrency/fencing, atomic budget races, replay determinism, and `PRE_DISPATCH` vs `UNKNOWN` delivery).
- Handle tests (`platform/tests/` and `ui/tests/`) cleanly with zero skipped or dead tests:
  1. Keep retained-service tests (`artifacts`, `reviews`, `verification`, `sessions`, `sharing`, `identity`, `reporting`, `tracing`, `administration`, `WorkBudget`) and all landed v4 (`sdk`, `catalog`, `resources`, `architecture`) tests green at every milestone.
  2. When building `M3`–`M8`, write fresh v4 conformance tests (referencing git tag `v3-reference` for behavioral edge cases) covering C5/C6/C7, ADLC file/Git completion, exact-subject Human Review, Temporal recovery, placement/cleanup, and browser journeys.
  3. Never leave `@pytest.mark.skip`, `xfail`, orphaned fixtures, or dead test helpers behind.
- Adversarial Review Gate (required once at the end of every milestone M1–M8, after all milestone tests, Deletion Gate, and dead-code sweeps pass):
  - Launch a read-only `delegate_task` on **Astra 6.2 (High)** as the independent reviewer (or **Opus 5.5 (High)** if this thread itself is running on Astra 6.2).
  - Have the reviewer audit the milestone `git diff` and test output strictly against ADR-0001..0003 clauses, the 9x9 lower-triangular DSM, SOLID/hexagonal boundaries, concurrency/security invariants, `AGENTS.md` design & engineering taste (root-cause abstractions, clean ownership, zero band-aid patches or global state), anti-slop budgets, zero backward-compatibility shims, and zero dead code, returning `BLOCKING` vs `NON-BLOCKING` findings without editing files.
  - Define `BLOCKING` narrowly: ADR invariant violations, security/secret/SSRF/authz/trust-tier bugs, concurrency/replay/idempotency/teardown correctness bugs, DSM/hexagonal breaks, leaked private plumbing or hidden mutable globals, band-aid patches that break ownership boundaries, or broken core milestone contracts. Speculative corner cases, stylistic preferences, or redundant validation of already-enforced invariants are `NON-BLOCKING`.
  - Cap review loops at **max 2 passes per milestone** (1 initial audit + at most 1 fresh re-check after substantive fixes). Fix every valid `BLOCKING` finding at the root abstraction, run `./scripts/v4_gate.sh` and full milestone tests after EVERY pass (including Pass 2), and instruct the re-check reviewer to also flag any review-induced bloat/slop before advancing.
- Batch Docker builds, Temporal recovery, Kubernetes/OpenShell zero-vault remote matrices, and full browser E2E suites at coherent milestone boundaries (M4, M6, M7, M8) using rebuilt source-matched images on dedicated Lumora infrastructure.
- Keep paid provider scenarios strictly opt-in with bounded budgets; record exact source/image digests, real vs simulated scope, and unverified gaps in `docs/evidence/`.

## 11. CLEANUP, DEAD-CODE ELIMINATION, AND DOCUMENTATION DISCIPLINE

Lumora is a fresh platform: zero backward compatibility, zero permanent parallel systems, zero dual wire readers, zero format converters, zero import aliases, and zero dead code.

At each milestone (`M3`–`M8`):
- Run an explicit dead-code sweep across touched Python (`platform/src/`, `platform/tests/`) and UI (`ui/client/src/`) trees—removing unimported modules, orphaned routes, unused symbols/exports, and obsolete helpers—and perform a full-repo dead-code audit at M8.
- Keep `platform/tests/architecture/v4_ratchet_baseline.json` (`0`) and `LEGACY_DSM_ALLOWLIST` (`0`) permanently empty, and prune remaining legacy sections from `docs/program-platform-development.md`, UI (`M7`), and `.cursor/skills/`.

Maintain strictly within line limits (verified by test):
- `docs/architecture/adr/README.md` (<=60 lines) and immutable ADR-0001..0003
- `docs/architecture/coordinator-programs/README.md` (<=25 lines)
- `docs/status.md` (<=100 lines): current facts and active milestone
- `docs/plan.md` (<=120 lines): active step, deletion gates, acceptance, and remaining milestones
- `docs/evidence/README.md` (<=80 lines): compact evidence index
- `docs/architecture/README.md`: concise overview + 9x9 Axiomatic Design Matrix + Current main vs v4 Target map
- `docs/program-platform-development.md`: implemented contracts only
- `ui/README.md` & `integrations/README.md`: current UI and Run Engine seam contracts

## 12. AUTONOMY, ESCALATION, AND COMPLETION

Work autonomously through implementation, integration, verification, deletion gates, dead-code sweeps, adversarial reviews, and documentation within existing authorization. Checkpoint reports do not stop work.

Stop and ask the user when:
- Companion Run Engine Seam Gate (after M2 before M3 for RE-10, and after M5 before M6 for RE-09):
  Check whether the required seam is already implemented in the installed `/Users/odaiodeh/IdeaProjects/run-engine` checkout.
  - If already implemented and verified, continue immediately without stopping.
  - If NOT yet implemented, STOP after finishing and verifying the preceding milestone (M2 for RE-10; M5 for RE-09), report what is complete, and ask the user how they want to handle the companion Run Engine seam, presenting these options:
    1. Run a separate focused task/thread in `/Users/odaiodeh/IdeaProjects/run-engine` pointing at Lumora’s `integrations/run-engine-invocation-retry-descriptor-request.md` (RE-10) and/or `integrations/run-engine-attempt-envelope-request.md` (RE-09) — recommended for crisp repo ownership (implementing both RE-10 and RE-09 together avoids pausing again before M6).
    2. Authorize this `/goal` session to implement ONLY the specified RE-10 (and optionally RE-09) seam directly in `/Users/odaiodeh/IdeaProjects/run-engine` and update `integrations/README.md`.
- A frozen ADR (0001–0003) conflicts with reality—never edit a frozen ADR silently; propose a numbered superseding ADR (ADR-0004) for user approval.
- A companion Run Engine change beyond specified RE-09/RE-10 is needed, or authorization is needed for paid/live runs or git commit/push.

Before declaring the overall goal complete, verify the forbidden-symbol ratchet and `LEGACY_DSM_ALLOWLIST` are both empty (0 entries), confirm the full-repo dead-code audit is clean across `platform/` and `ui/`, and audit every ADR-0001..0003 clause and platform obligation against current-source evidence.
