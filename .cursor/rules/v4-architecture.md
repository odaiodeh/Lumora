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
- At every milestone (`M3`–`M8`), run a dead-code sweep across touched Python
  (`platform/src/`, `platform/tests/`) and UI (`ui/client/src/`) trees and delete
  unimported modules, orphaned routes, unused exports, and dead fixtures/Helm keys.
- Clean-slate v4 test discipline: legacy v3 layers and v3-only tests were purged
  after `M2` (preserved in git at tag `v3-reference`). Keep retained-service tests
  and landed v4 tests green at every milestone, cover proven product behaviors
  (C5/C6/C7, ADLC file/Git completion, exact-subject Human Review, Temporal
  recovery, placement/cleanup, browser journeys) with fresh v4 tests as `M3`–`M8`
  land, and allow zero `@pytest.mark.skip`, `xfail`, or orphaned fixtures.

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
  DSM import graph, the empty (`0`) forbidden-symbol ratchet, doc line budgets,
  relative link checks, and v4 production anti-slop limits. Never reintroduce any
  legacy v3 symbol or allowlist.

## Anti-Slop, Design Taste & Review Hygiene

- **Single Always-Loaded Contract:** Follow `AGENTS.md` (engineering & design taste)
  and run `./scripts/v4_gate.sh` after every edit AND after every review-fix pass.
- **Mechanical Budgets (enforced by `./scripts/v4_gate.sh`):** Strict `ruff`
  (`E,F,I,UP,B,S,ASYNC,C901<=15`), every v4 production module `<= 450` lines,
  every production function/method `<= 90` lines, zero `eval()`/`exec()`, zero
  `# noqa: S`, zero private `_...` parameters on public APIs, zero cross-object
  `_private` attribute poking, zero hidden mutable module globals/singletons,
  and zero unregistered/test plugins inside `platform/src/plugins/`.
- **Refactor at the Root:** Fix bugs and review findings by decomposing cohesive
  responsibilities cleanly—never by bolting ad-hoc flags, nested closures,
  global dicts, or duplicate guards onto existing methods.
- **Cohesive Tests:** Put every regression test as a small, focused test inside
  its owning feature test module (`<= 600` lines/file, `<= 200` lines/fn,
  module-scope imports only); never create catch-all
  `test_*_review_regressions.py` or `test_*_pass*_regressions.py` mega-files.
- **Bounded Adversarial Reviews:** Cap adversarial review at **max 2 passes per
  milestone** (1 audit + at most 1 re-check), auditing both correctness/ADR
  invariants and `AGENTS.md` design taste, and re-running `./scripts/v4_gate.sh`
  after every pass.
