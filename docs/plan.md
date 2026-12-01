# Lumora: Active Plan (`v4-Final` Migration `M0 -> M8`)

Updated: 2026-12-01. Read [status](status.md) and [frozen ADRs](architecture/adr/README.md)
(`ADR-0001..0003`) before coding. [coordinator-programs/README.md](architecture/coordinator-programs/README.md)
is superseded; finish zero of C8–C10 against Program v13.

## Cutover Discipline

1. **In-place on `main`:** Land the new layer, migrate callers, execute that
   milestone's Hard Deletion Gate in the same milestone, and keep CI green.
2. **Shrinking ratchet:** `platform/tests/architecture/test_v4_invariants.py`
   tracks forbidden legacy `(location, symbol)` refs; it can only shrink and
   MUST reach **zero** at `M8`.
3. **Port before delete:** C5/C6/C7, file/Git completion, exact-subject Human
   Review, and ADLC journeys MUST pass on v4 before `M4` deletes v3 hosts.

```text
  [DONE] M0 ──▶ [NEXT] M1 (DP1||2) ──▶ M2 (DP3) ──▶ M3 (DP4+RE10) ──▶ M4 (DP5+6)
                                                                          │
  M8 (Remote+Release) ◀── M7 (1:1 UI) ◀── M6 (DP8+9+RE09) ◀── M5 (DP7) ◀──┘
```

## Active Step: `M1` — SDK & Catalog (`DP1 || DP2`)

- **Build:** `lumora/sdk/` (`@port`, `@host_port`, `@contract`, `Contract[I,O,E]`,
  `StreamDelivery`, `ContractAdapter`, `Ref[P]`, `Slot`, `ProgramSlot`,
  `SlotRequires`, `ShapeRule`, `Effects`, `Mediation`, `ToolSource`,
  `ToolSelection`, `HttpAuth`, `BearerAuth`, `Plugin`, `PolicyPreset`,
  `OperationContext`, `ProgramRuntime`, `FailureKind`, `sdk/testing.py`) with
  **zero** imports from `lumora.*` or external SDKs; `lumora/catalog/`
  (Tier-1/Tier-2 loader, registries, declarative `ShapeRule` engine);
  `sdk.__all__` snapshot test.
- **Delete Gate:** Remove duplicate ad-hoc interface definitions as callers move.
- **Verify:** Cold-import purity of `lumora.sdk`, golden schema, nominal
  `refines=`, `ContractAdapter`, and `ShapeRule` engine tests pass.

## Remaining Milestones (`M2 -> M8`)

- **`M2` — Resources & Probes (`DP3`):**
  - *Build:* `lumora/resources/` (UUID `Ref[P]`, `AsyncExitStack` DAG builder
    with `ATTEMPT_SHARED`/`EDGE_ISOLATED`, `.probe()`, worker-lifetime
    credential-free `HttpClientPool`, `/api/resources?provides=`). Move
    `plugins/{processes,workspaces}.py` -> `lumora/operations/host/`. Port
    Resource plugins (`openai`, `openai_compatible`, `gemini`, `mcp`,
    `retrieval`, `ssh`, `openshift`, auth connectors).
  - *Delete Gate:* Delete `plugins/actions`, `mcp_proxy`,
    `elements/categories/{llm,provider,retriever,tool}_builder.py`,
    `elements/{llms,providers,retrievers,cards}`.
  - *Verify:* Diamond dedup, `EDGE_ISOLATED`, cycle rejection, fault-injected
    LIFO teardown, `.probe()`, and `?provides=` API tests.
- **`M3` — Operations & Safe Delivery (`DP4` + Run Engine `RE-10`):**
  - *Build:* Land **RE-10** in companion `run-engine` (`max_attempts` + 3-state
    `DispatchPhase = PRE_DISPATCH | DISPATCHED | UNKNOWN`). Build
    `lumora/operations/` (`OperationInvoker`, `Effects`, `Mediation`,
    `ShapeRule` wiring, `ToolSource`/`ToolSelection`). Port `codex`, `claude`,
    `web`, `git`, `github_actions`, `artifacts`, `human_review`, `verification`,
    `a2a`, `agents.run@1` (`Mediation.FULL`) + `agents.deep@1` (`Mediation.NONE`).
  - *Delete Gate:* Delete `SingleTool`/`McpProxyTool`, `tools`-vs-`providers`
    split, `plugins/deep_agent` package (folded into `plugins/agents`),
    unconditional unsafe retry default, and migrated `elements/` ops.
  - *Verify:* Local + Temporal `PRE_DISPATCH` vs `DISPATCHED`/`UNKNOWN`
    (`max_attempts=1` + `OUTCOME_UNKNOWN`), `Mediation.NONE` sandbox gate,
    `/api/callables?contract=`.
- **`M4` — Programs, `lumora.graph@1` & Lockfiles (`DP5 -> DP6`, BIG DELETE GATE):**
  - *Build:* v4 `ProgramRuntime`, `Slot`/`ProgramSlot`/`CallBinding`,
    `lumora.graph@1` (`CallStep`, 3-scope state, lexical-order parallel writes,
    local `MatchRoute`/`RuleRoute`, `JoinPolicy.ACTIVE`, reducible loops,
    Artifact Claim-Check), `lumora.{map,repeat,choose,wait}@1`,
    `programs/revisions/` (`RevisionManifest`, drift, republish), `step.uid#visit`
    occurrences + resumable cursor (**C8 backend**). Port `adlc`, `adlc_git`,
    `human_review`, `verification`, `testing`, `agents.loop@1`.
  - *BIG DELETE GATE:* Delete ALL of `lumora/elements/`, `ProgramCompiler` graph
    path, `NativeGraphStrategy`, `CustomCoordinatorStrategy`, `PreparedGraph`,
    `PreparedCoordinator`, `programs/graph/*`, `ProgramGraphState`,
    `AgentProgramGraphState`, `GraphElementSpec`, `ProgramState.output`,
    `_graph_sites`, `ChildContracts`, `ConfiguredInterface`,
    `PluginDefinition.{elements,graph_validators}`, `plugins/{mas,routing,human_interaction}`,
    and formats v13/bundle v2/state v4/elements v4.
  - *Verify:* Zero `runengine.programs.graph`/`lumora.elements` imports; Local +
    Temporal replay of all 4 visual/Python pairings, joins, loops, zero-worker
    routing, C5/C6/C7 & ADLC journeys, drift/republish, C8 cursor.
- **`M5` — Admission, `My Connections` & `ExecutionBudget` (`DP7`):**
  - *Build:* `admissions/` (`AdmitExecution`, `AdmissionRecord`),
    `connections/` (`OAuthAppRegistry`, `My Connections`, `CredentialBroker`
    single-flight + CAS + `invalid_grant` fencing + Jira 3LO + `OWNER`/`CALLER`),
    `budgets/` (micro-USD `BudgetLedger`, monotonic chains, 3-phase
    Reserve/Top-Up/Settle, workflow-time deadlines, `FAIL_FAST`/`GRACEFUL`).
    Policy-deny remote Connection use until `M6`.
  - *Delete Gate:* Delete `services/auth` `AuthHandle` closures, direct
    credential lookups in `services/access/admission.py`, non-`AdmitExecution`
    entrypoints.
  - *Verify:* Refresh concurrency & stale-refresher fencing, parallel `map`
    budget race, replay-idempotent Reserve/Settle, `OUTCOME_UNKNOWN` hold.
- **`M6` — Ingress, Policy & Zero-Vault (`DP8 -> DP9` + Run Engine `RE-09`):**
  - *Build:* Land **RE-09** in `run-engine` (`attempt_envelope`: suspended-Job
    -> OwnerRef-Secret -> resume + orphan GC; stdin prelude). Build
    `admissions/subscriptions/`, `policy/` (`AdmissionPolicy`, `PolicyPresets`,
    Tier-1/Tier-2 manifest loader), `executions/gateway/` (`AttemptToken`,
    `AttemptGateway`, taint redaction, Egress Auth Proxy), Zero-Vault `receiver.py`.
  - *ZERO-VAULT DELETE GATE:* Remove receiver `mongo_uri`/`redis_uri`/vault keys,
    `MongoConfigurationSecrets`, `RedisApprovalGate`, `RedisInteractionStore`,
    `FileWorkflowCredentials`, duplicate schedule/event admission, and
    `integrations/run-engine-private-receiver-delivery-request.md`.
  - *Verify:* Canary secret absent from Temporal, logs, pod YAML, outputs &
    errors; bad `AttemptToken` rejected; Tier-2 zero Control-Plane import.
- **`M7` — 1:1 Product UI Cutover:**
  - *Build:* 4-tab Library (`Programs | Operations | Resources | My Connections`),
    `Executions`, `Reviews`, `Triggers`; schema pickers; `CallStep` + local
    route canvas; `.probe()`; OAuth 3LO Connect; drift/republish; resumable
    overlays & budget meters (**C8 UI**).
  - *Delete Gate:* Delete `ConditionalRouteEditor.tsx`, `ElementContracts.tsx`,
    `ResourceCategory` pickers, legacy `AgentRepository`/`AgenticTemplates`/`ScheduledWorkflows`.
  - *Verify:* `tsc`, `vite build`, API contract checks, full browser E2E journey.
- **`M8` — Remote Matrix & Release Acceptance (**C9 + C10**):**
  - *Build & Verify:* Rebuild matched Control Plane, Temporal worker, and
    Zero-Vault K8s/OpenShell images + Helm wiring; pass Local/Temporal x
    Thread/Process/K8s/OpenShell matrix + adverse cleanup + ADLC E2E; assert
    ratchet is **empty (`0`)**; audit every `ADR-0001..0003` clause in
    `docs/evidence/`. Prune remaining legacy doc sections & skills.
