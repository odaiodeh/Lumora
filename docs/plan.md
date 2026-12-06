# Lumora: Active Plan (`v4-Final` Migration `M0 -> M8`)

Updated: 2026-12-06. Read [status](status.md) and [frozen ADRs](architecture/adr/README.md)
(`ADR-0001..0003`) before coding. [coordinator-programs/README.md](architecture/coordinator-programs/README.md)
is superseded; zero work targets legacy Program v13.

## Cutover Discipline

1. **Clean-slate v4 on `main`:** Legacy v3 Python layers were purged (`v3-reference`
   git tag preserved); `M5 -> M8` builds cleanly on v4.
2. **Zero-ratchet invariant:** `platform/tests/architecture/test_v4_invariants.py`
   enforces `v4_ratchet_baseline.json == {}` (`0`) and `LEGACY_DSM_ALLOWLIST == 0`.
3. **Behavioral parity:** Cover C5/C6/C7, file/Git completion, exact-subject Human
   Review, and ADLC journeys with fresh v4 tests as `M5 -> M8` land.

```text
  [DONE] M0 -> M1 -> M2 -> M3 (RE-10) -> M4 (Graph+Lockfiles) ──▶ [NEXT] M5 (DP7)
                                                                            │
  M8 (Remote+Release) ◀── M7 (1:1 UI) ◀── M6 (Zero-Vault+RE09) ◀────────────┘
```

## Completed Milestones (`M0 -> M4`)

- **`M0` — Freeze & Hygiene:** Frozen `ADR-0001..0003`, renamed `services/connections`
  -> `infrastructure/clients`, seeded `test_v4_invariants.py` ratchet & RE-09/RE-10 specs.
- **`M1` — SDK & Catalog (`DP1 || DP2`):** Pure `lumora/sdk/` + `lumora/catalog/`
  (Tier-1/Tier-2 loader, `ShapeRuleEngine`, `ContractAdapterEngine`). Passed review gate.
- **`M2` + Legacy Purge (`DP3`):** `lumora/resources/` (`ResourceDagBuilder`,
  `ResourceProbeService`, `ResourceLibraryService`, `MongoResourceStore`, DNS-pinned
  `HttpxClientPool`, sandboxed `SubprocessSshTransport`), canonical `/api/resources`,
  8 Resource plugins, full v3 purge (`ratchet == 0`, `DSM allowlist == 0`).
- **`M3` — Operations & Safe Delivery (`DP4` + `RE-10`):** `lumora/operations/`
  (`OperationInvoker`, RE-10 `DispatchPhase`/`max_attempts=1`, `MediationGate`,
  `TaintRedactor`, `ToolSelectionResolver`, `LocalSubprocessRunner`, `LocalWorkspaceFiles`),
  10 Operation plugins (`web`, `git`, `github_actions`, `codex`, `claude`, `a2a`, `agents`,
  `artifacts`, `human_review`, `verification`), `/api/callables` + `/api/operations`.
  Passed 2-pass Astra 6.2 High Adversarial Review Gate.
- **`M4` — Programs, `lumora.graph@1` & Lockfiles (`DP5 -> DP6`, BIG DELETE GATE):**
  `LocalProgramRuntime` & `RunEngineProgramRuntime` (zero `runengine.programs.graph`),
  built-in `lumora.graph@1` (`CallStep`, 3-scope state, lexical writes, local routes,
  `JoinPolicy.ACTIVE`, reducible loops, `FileBlobStore` Claim-Check),
  `lumora.{map,repeat,choose,wait}@1`, `programs/revisions/` (non-secret `RevisionManifest`,
  transitive/schema/adapter drift, republish, adoption, Tier-2 publishing),
  `MongoProgramStore`, C8 `OccurrenceRecorder`/`OccurrenceRegistry`, `/api/programs`,
  `/api/executions/{execution_id}/occurrences`, and ported `adlc`, `adlc_git`,
  `human_review.gate@1`, `verification.gate@1`, `agents.loop@1`. Verified
  Local + Temporal full parent/child history replay & 2-pass Astra 6.2 High review gate
  ([evidence](evidence/2026-12-06-m3-m4-operations-programs.md)).

## Active Step: `M5` — Admission, `My Connections` & `ExecutionBudget` (`DP7`)

- **Build:** `admissions/` (`AdmitExecution`, `AdmissionRecord`),
  `connections/` (`OAuthAppRegistry`, `My Connections`, `CredentialBroker`
  single-flight + CAS + `invalid_grant` fencing + Jira 3LO + `OWNER`/`CALLER`),
  `budgets/` (micro-USD `BudgetLedger`, monotonic chains, 3-phase
  Reserve/Top-Up/Settle, workflow-time deadlines, `FAIL_FAST`/`GRACEFUL`).
  Policy-deny remote Connection use until `M6`.
- **Delete Gate:** Delete `services/auth` `AuthHandle` closures, direct
  credential lookups in `services/access/admission.py`, non-`AdmitExecution`
  entrypoints.
- **Verify:** Refresh concurrency & stale-refresher fencing, parallel `map`
  budget race, replay-idempotent Reserve/Settle, `OUTCOME_UNKNOWN` hold.

## Remaining Milestones (`M6 -> M8`)

- **`M6` — Ingress, Policy & Zero-Vault (`DP8 -> DP9` + Run Engine `RE-09`):**
  - *Build:* Consume **RE-09** (`attempt_envelope` already landed in `run-engine`
    `f9dbca1`). Build `admissions/subscriptions/`, `policy/` (`AdmissionPolicy`,
    `PolicyPresets`, Tier-1/Tier-2 manifest loader), `executions/gateway/`
    (`AttemptToken`, `AttemptGateway` cursor-resumable `ControlEnvelope` stream,
    taint redaction, Egress Auth Proxy), Zero-Vault `receiver.py`.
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
