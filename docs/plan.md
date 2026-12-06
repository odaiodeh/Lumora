# Lumora: Active Plan (`v4-Final` Migration `M0 -> M8`)

Updated: 2026-12-06. Read [status](status.md) and [frozen ADRs](architecture/adr/README.md)
(`ADR-0001..0003`) before coding. [coordinator-programs/README.md](architecture/coordinator-programs/README.md)
is superseded; zero work targets legacy Program v13.

## Cutover Discipline

1. **Clean-slate v4 on `main`:** Legacy v3 Python and UI layers are purged (`v3-reference`
   git tag preserved); `M8` closes release acceptance cleanly on v4.
2. **Zero-ratchet invariant:** `platform/tests/architecture/test_v4_invariants.py`
   enforces `v4_ratchet_baseline.json == {}` (`0`) and `LEGACY_DSM_ALLOWLIST == 0`.
3. **Behavioral parity:** Cover C5/C6/C7, file/Git completion, exact-subject Human
   Review, and ADLC journeys with fresh v4 tests as `M8` lands.

```text
  [DONE] M0..M7 (DP1..DP9 + RE-09/RE-10 + 1:1 Studio UI) ──▶ [NEXT] M8 (Remote + Release)
```

## Completed Milestones (`M0 -> M7`)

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
  10 Operation plugins, `/api/callables` + `/api/operations`. Passed 2-pass review gate.
- **`M4` — Programs, `lumora.graph@1` & Lockfiles (`DP5 -> DP6`, BIG DELETE GATE):**
  `LocalProgramRuntime` & `RunEngineProgramRuntime` (zero `runengine.programs.graph`),
  built-in `lumora.graph@1`, `lumora.{map,repeat,choose,wait}@1`, `programs/revisions/`
  (non-secret `RevisionManifest`, drift, republish, adoption, Tier-2 publishing),
  `MongoProgramStore`, C8 occurrences, ported ADLC/Git/Review/Verification/Agent loop
  ([evidence](evidence/2026-12-06-m3-m4-operations-programs.md)).
- **`M5` — Admission, `My Connections` & `ExecutionBudget` (`DP7`):** Uncoupled
  `lumora/connections/` (`OAuthAppRegistry`, `My Connections`, `CredentialBroker` with Redis
  single-flight + CAS fencing, Jira 3LO `OWNER`/`CALLER`), `lumora/budgets/` (exact micro-USD
  `BudgetLedger`, monotonic chains, 3-phase Reserve/Top-Up/Settle, `OUTCOME_UNKNOWN` holds,
  workflow-time deadlines), `lumora/admissions/` (`AdmitExecution`, `AdmissionRecord`),
  `/api/{connections,admissions,budgets}`, and M5 Delete Gate
  ([evidence](evidence/2026-12-06-m5-admission-connections-budgets.md)).
- **`M6` — Ingress, Policy & Zero-Vault (`DP8 -> DP9` + `RE-09`, ZERO-VAULT DELETE GATE):**
  `lumora/admissions/subscriptions/`, `lumora/policy/` (`AdmissionPolicy`, Ed25519 Tier-2
  zero-import loader), `lumora/executions/gateway/` (`AttemptToken`, durable
  `MongoAttemptStateStore`, gap-free `ControlEnvelope` downlink, `EgressAuthProxy`,
  `ZeroVaultExecutionDispatcher` + `ZeroVaultProcessExecutor` over RE-09 framed stdin),
  Zero-Vault `bootstrap/receiver.py`, and Zero-Vault Delete Gate
  ([evidence](evidence/2026-12-06-m6-ingress-policy-zero-vault.md)).
- **`M7` — 1:1 Product UI Cutover (Developer Cockpit Studio, UI DELETE GATE):**
  Clean-slate 6-layer lower-triangular DSM UI in `ui/client/src/` (`@xyflow/react`,
  Zod v4, configurable-baseUrl `ControlPlaneClient`, `ResumableExecutionStream`), thin
  `/api/admissions` list/execute/approvals backend seams, unified `Design | JSON Draft |
  Live Run` spatial graph, clickable `MatchRoute`/`RuleRoute` bounded-loop edges, inline
  `+ Add Step` schema picker, live `ShapeRule` inspector, drift/republish, 4-tab Library
  (`Programs | Operations | Resources | My Connections`), Action Inbox (mediated approvals
  + exact-subject Human Reviews + alerts), Triggers, `Cmd+K`, automated UI DSM guards,
  100% legacy v3 UI purge, and 7-journey live headless Chrome E2E verification
  ([evidence](evidence/2026-12-06-m7-product-ui-cutover.md)).

## Active Step: `M8` — Remote Matrix & Release Acceptance (`C9 + C10`)

- **Build & Verify:** Rebuild matched Control Plane, Temporal worker, UI, and
  Zero-Vault K8s/OpenShell images + Helm wiring; pass Local/Temporal x
  Thread/Process/K8s/OpenShell matrix + adverse cleanup + ADLC E2E; assert
  ratchet is **empty (`0`)**; run full-repo dead-code audit across `platform/` and `ui/`;
  audit every `ADR-0001..0003` clause in `docs/evidence/`. Prune remaining legacy doc
  sections & `.cursor/skills/`.
