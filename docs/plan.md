# Lumora: Active Plan (`v4-Final` Migration `M0 -> M8`)

Updated: 2026-12-03. Read [status](status.md) and [frozen ADRs](architecture/adr/README.md)
(`ADR-0001..0003`) before coding. [coordinator-programs/README.md](architecture/coordinator-programs/README.md)
is superseded; finish zero of C8–C10 against Program v13.

## Cutover Discipline

1. **Clean-slate v4 on `main`:** Legacy v3 Python layers were purged after `M2`
   (preserved at git tag `v3-reference`); `M3 -> M8` builds cleanly on v4.
2. **Zero-ratchet invariant:** `platform/tests/architecture/test_v4_invariants.py`
   enforces `v4_ratchet_baseline.json == {}` (`0`) and `LEGACY_DSM_ALLOWLIST == 0`.
3. **Behavioral parity:** Cover C5/C6/C7, file/Git completion, exact-subject Human
   Review, and ADLC journeys with fresh v4 tests as `M3 -> M8` land (using
   `git show v3-reference:<path>` for historical edge-case reference).

```text
  [DONE] M0 -> M1 (DP1||2) -> M2 (DP3) ──▶ [NEXT] M3 (DP4+RE10) ──▶ M4 (DP5+6)
                                                                          │
  M8 (Remote+Release) ◀── M7 (1:1 UI) ◀── M6 (DP8+9+RE09) ◀── M5 (DP7) ◀──┘
```

## Completed Milestones (`M0 -> M2`)

- **`M0` — Freeze & Hygiene:** Frozen `ADR-0001..0003`, renamed `services/connections`
  -> `infrastructure/clients`, seeded `test_v4_invariants.py` ratchet & RE-09/RE-10 specs.
- **`M1` — SDK & Catalog (`DP1 || DP2`):** Pure `lumora/sdk/` + `lumora/catalog/`
  (Tier-1/Tier-2 loader, `ShapeRuleEngine`, `ContractAdapterEngine`). Passed review gate.
- **`M2` + Legacy Purge (`DP3`):** `lumora/resources/` (`ResourceDagBuilder`,
  `ResourceProbeService`, `ResourceLibraryService`, `MongoResourceStore`, DNS-pinned
  `HttpxClientPool`, sandboxed `SubprocessSshTransport`), canonical `/api/resources`,
  `lumora/operations/host/`, 8 pure-SDK plugins (`plugins/*/plugin.py`), and full
  v3 Python purge (`v4_ratchet_baseline.json == 0`, `LEGACY_DSM_ALLOWLIST == 0`,
  `v3-reference` git tag preserved). Passed adversarial review gates.

## Active Step: `M3` — Operations & Safe Delivery (`DP4` + Run Engine `RE-10`)

- **Gate:** Blocked on Companion Run Engine **RE-10** (`max_attempts` + 3-state
  `DispatchPhase = PRE_DISPATCH | DISPATCHED | UNKNOWN`) in `run-engine` (currently `6039344`).
- **Build:** `lumora/operations/` (`OperationInvoker`, `Effects`, `Mediation`,
  `ShapeRule` wiring, `ToolSource`/`ToolSelection`). Port `codex`, `claude`, `web`,
  `git`, `github_actions`, `artifacts`, `human_review`, `verification`, `a2a`,
  `agents.run@1` (`Mediation.FULL`) + `agents.deep@1` (`Mediation.NONE`).
- **Delete Gate:** Delete `SingleTool`, `tools`-vs-`providers` split, `plugins/deep_agent`
  package (folded into `plugins/agents`), unconditional unsafe retry default, and
  migrated `elements/` ops.
- **Verify:** Local + Temporal `PRE_DISPATCH` vs `DISPATCHED`/`UNKNOWN`
  (`max_attempts=1` + `OUTCOME_UNKNOWN`), `Mediation.NONE` sandbox gate,
  `/api/callables?contract=`.

## Remaining Milestones (`M4 -> M8`)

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
