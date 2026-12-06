# 2026-12-06: M3 (Operations & Safe Delivery) and M4 (Programs, `lumora.graph@1`, `RevisionManifest` & Big Delete Gate)

## Summary

Landed and verified **M3 (`DP4` + Run Engine `RE-10`)** and **M4 (`DP5 -> DP6` + Big Delete Gate)** against frozen `ADR-0001..0003` on top of Run Engine `f9dbca150c3dab3e4054ca56a6c242e7dbbf0f99`.

## Verified Invariants

- **9x9 MIT Axiomatic Design Matrix & Hexagonal Boundaries (`test_v4_invariants.py`, `test_boundaries.py`):** 26/26 passing. `v4_ratchet_baseline.json == {}` (`0`), `LEGACY_DSM_ALLOWLIST == 0`, zero `lumora.elements`, zero `runengine.programs.graph`, zero `plugins/{mas,routing,human_interaction,deep_agent}`, all production modules `<= 450` lines and functions `<= 90` lines, zero dead modules/unused private symbols, zero hidden mutable globals, zero cross-object private attribute pokes, strict pure-unit vs. integration/E2E separation, and zero catch-all regression dump test files.
- **M3 (`lumora/operations/` + 10 pure-SDK Operation plugins + `/api/callables`):**
  - `OperationInvoker` with required `owner_id`, LIFO `AsyncExitStack` resource teardown, DAG-wide `TaintRedactor` (outputs, events, spans, `ExecutionFailure.code`, `BudgetReport`), host-owned `MediationGate.filter_host_ports()`, local-only self-contained JSON Schema validation, and strict-integer `LocalBudgetPort`.
  - Run Engine **RE-10** adapter (`lumora/operations/adapters/run_engine.py`): real Local + Temporal replay proving `max_attempts=1` overrides worker `delivery_max_attempts=3` for `UNSAFE`/`RECONCILABLE`, dispatch-phase-first uncertainty preservation (`OUTCOME_UNKNOWN`), and reconciliation.
  - `LocalSubprocessRunner` (`start_new_session=True`, bounded streaming, unconditional `os.killpg`) and `LocalWorkspaceFiles` (`O_NOFOLLOW` descriptor walks, atomic temp+fsync+replace).
  - 10 Operation plugins: `web` (origin-pinned, forbidden `Host` override), `git` (native trailer parsing, reconciliation), `github_actions` (segment/dot validation), `codex`, `claude` (`stdin` prompt passing), `a2a` (task ID verification + reconcile), `agents` (`agents.run@1` + `agents.deep@1` with tool forwarding), `artifacts`, `human_review`, `verification` (sandboxed configured command + byte-digest stability).
- **M4 (`lumora/programs/`, `lumora/programs/revisions/`, 6 coordinator plugins, `/api/programs`, `/api/executions/{id}/occurrences`):**
  - Built-in `lumora.graph@1`: `CallStep`, 3-scope state (`input`, `results.<step>`, `values.<chan>` with `SINGLE`/`APPEND`/`MERGE_MAP`), lexical parallel writes, sibling cancellation on failure, local `MatchRoute`/`RuleRoute` (preserving unconditional edges), `JoinPolicy.ACTIVE` (both loop-feeding-join and loop-internal joins verified deadlock- and double-execution-free), dominator-tree reducibility check rejecting irreducible loops, `results[Loop(h)]` clearing on back-edges, and durable `FileBlobStore` Claim-Check.
  - Unified `LocalProgramRuntime` & `RunEngineProgramRuntime` (zero `runengine.programs.graph`): `Slot[C]` accepts `OperationBinding` (RE-10 + reconcile) or `ProgramBinding` (pinned/inline, zero auto-retry, `environment_imports`), `ContractAdapter` runtime execution, host-owned placement & `approval_policy`, owner-checked pinned child revisions, and C8 monotonic `OccurrenceRecorder`/`OccurrenceRegistry`.
  - Immutable 100% non-secret `RevisionManifest`: recursive layout stripping, `SlotRequires` enforcement (including collection elements), signed Tier-2 operation publishing, transitive/schema/adapter drift detection, 1-click republish, schema-guided child revision adoption, and crash-safe `MongoProgramStore` rollback.
  - Product coordinators: `adlc.deliver@1` & `adlc_git.deliver@1` (end-to-end execution with shipped plugins + strict exact-digest verification), `human_review.gate@1` (injected `ReviewDecisionStore` `@host_port` + `ReviewSchema.validate_response` + root provenance), `verification.gate@1` (`expected_sha256` verification), `agents.loop@1`, `lumora.{map,repeat,choose,wait}@1`.

## Real vs. Simulated Services & Replay Proof

- **Real services:** Local MongoDB (`127.0.0.1:27017`) for `MongoProgramStore`, real disposable Temporal Server (`WorkflowEnvironment.start_local()`) + `CoordinationWorker` + `Replayer` (`SandboxedWorkflowRunner`) replaying ALL parent and child workflow histories across `Graph->Graph`, `Graph->Python`, `Python->Graph`, `Python->Python`, durable `lumora.wait@1` timers, reducible loops, and `JoinPolicy.ACTIVE` joins, plus real Git subprocess execution for `git` and `adlc_git`.
- **Simulated/local:** In-memory/mock HTTP transports and stub LLM/approval handlers where external cloud providers are not called.

## Adversarial Review Gate (Astra 6.2 High)

- **M3:** Pass 1 (16 blocking) and Pass 2 (10 blocking) — all fixed at root abstraction and regression-tested.
- **M4:** Pass 1 (16 blocking) and Pass 2 (16 blocking + 2 non-blocking) — all fixed at root abstraction and verified across pure unit suites (`tests/programs/`) and real Mongo/ASGI/Temporal suites (`tests/integration/programs/`).
