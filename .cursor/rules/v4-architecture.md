---
description: Binding v4-Final Lumora architecture rules, ADR governance, anti-drift guardrails, and M0-M8 cutover discipline across all file types.
alwaysApply: true
---

# Lumora v4-Final Architecture Constitution

Applies to all Python, TypeScript, UI, Helm, integration, and Markdown changes.

## Authoritative Sources

- **Constitutional ADRs (Immutable):** `docs/architecture/adr/README.md`,
  `0001-v4-program-model-and-runtime.md` (`K-01..K-12`),
  `0002-trust-connections-and-zero-vault.md` (`S-01..S-06`), and
  `0003-hierarchical-execution-budgets.md` (`B-01..B-05`).
- **Active Migration State:** `docs/status.md` (`<= 100` lines) and
  `docs/plan.md` (`<= 120` lines).
- **Disambiguation:** `docs/architecture/adr/` holds numbered platform
  constitutional ADRs (`0001-..`). Feature design reviews generated from
  `.cursor/files/ADR - Architecture Review Template.md` belong in `docs/designs/`.
- **Never edit a frozen ADR silently.** If reality conflicts with an Accepted
  ADR, stop and propose a superseding numbered ADR (`ADR-0004`).

## Non-Negotiable Anti-Drift & Forbidden Patterns

- Do **NOT** finish C8–C10 against Program v13 or native graph lowering;
  `docs/architecture/coordinator-programs/README.md` is superseded by `ADR-0001`.
- Never extend or reintroduce:
  - `lumora.elements.*`, `BaseElementSpec`, `ElementRegistry`, `ElementBundle`,
    `ResourceCategory`, `CategoryBuilders`, `$ref:` strings, union `Ref[A | B]`,
    `(category, rid)` keys, `SingleTool`, `McpProxyTool`,
  - `NativeGraphStrategy`, `CustomCoordinatorStrategy`, `PreparedGraph`,
    `PreparedCoordinator`, `ProgramGraphState`, `AgentProgramGraphState`,
    `GraphElementSpec`, `ProgramState.output`, `ProgramCompiler` graph lowering,
    `_graph_sites`, `ConditionalRoute`, `ResultRoute`, `runengine.programs.graph.*`,
    `ChildContracts`, `ConfiguredInterface`,
  - `plugins/{mas,routing,actions,human_interaction,deep_agent}`,
    `lumora.services.connections.*`, `AuthHandle`, `MongoConfigurationSecrets`,
    `RedisApprovalGate`, `RedisInteractionStore`, `FileWorkflowCredentials`,
    `MongoEventSources`, `lumora.services.scheduling.admission`,
    `lumora.executions.events`, or mythical `GraphLowerer`/`LoweringRegistry`
    abstractions.
- Never place security flags on `@port`/`@contract`, run Python callbacks in the
  Control Plane for dynamic `ShapeRule`s, import Tier-2 plugin Python in the
  Control Plane, persist credentials or `AttemptToken`s in Temporal history,
  env, params, or logs, use floating-point monetary budgets, auto-retry
  `Effects.UNSAFE` without affirmative `RE-10` `PRE_DISPATCH` proof, or build
  dual wire readers / compatibility aliases / dead fallback paths.
- At every Deletion Gate (`M2`–`M8`), run a dead-code sweep across touched
  Python (`platform/src/`, `platform/tests/`) and UI (`ui/client/src/`) trees
  and delete unimported modules, orphaned routes, unused exports, and dead
  fixtures/Helm keys in the same milestone.
- Handle existing tests (`platform/tests/`, `ui/tests/`) under a strict 3-bucket
  rule: keep retained-service tests green; port proven product-behavior tests
  (C5/C6/C7, ADLC file/Git completion, exact-subject Human Review, Temporal
  recovery, placement/cleanup, `test_boundaries.py` purity checks, browser
  journeys) to v4 contracts and `lumora.sdk.testing` BEFORE deleting their v3
  test files; delete tests covering only removed v3 internals and dead support
  helpers with zero `@pytest.mark.skip`, `xfail`, or orphaned fixtures.

## Hexagonal, Axiomatic Design & Ratchet Enforcement

- **MIT Axiomatic Design (Strictly Lower-Triangular Matrix):** Every milestone
  step (`M1 -> M8`) and every future feature, module, or addition MUST preserve
  the strictly lower-triangular `FR1..FR9 x DP1..DP9` Design Matrix in
  `docs/architecture/README.md` (zero entries above the main diagonal):
  `DP1/DP2 (sdk, catalog) <- DP3 (resources) <- DP4 (operations) <- DP5 (programs) <- DP6 (programs.revisions) <- DP7 (connections || budgets, admissions) <- DP8 (admissions.subscriptions) <- DP9 (policy, executions.gateway)`.
  Never introduce an upward import (`DP_i -> DP_j` for `j > i`), never couple
  uncoupled peers (`connections` <-> `budgets`), and attach any new FR/DP as an
  uncoupled peer or strictly below the diagonal.
- `lumora.sdk` has **zero** imports from `lumora.*` or external engine/provider SDKs.
- Capability plugins import **ONLY** from `lumora.sdk` (and `lumora.sdk.testing`
  in tests); allowlisted bridge plugins (`human_review`, `verification`,
  `artifacts`, `adlc`) may also import narrow contracts from
  `lumora.services.{reviews,verification,artifacts}.contracts`.
- `platform/tests/architecture/test_v4_invariants.py` enforces the lower-triangular
  DSM import graph, the shrinking `(location, symbol)` ratchet, doc line budgets,
  and relative link checks. Every milestone lands on `main`, migrates callers,
  executes its Deletion Gate, and shrinks the ratchet toward `0` at `M8`.
