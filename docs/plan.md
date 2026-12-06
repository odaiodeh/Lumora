# Lumora: Active Plan (`v4-Final` Migration `M0 -> M8`)

Updated: 2026-12-06. Read [status](status.md) and [frozen ADRs](architecture/adr/README.md)
(`ADR-0001..0003`) before coding. [coordinator-programs/README.md](architecture/coordinator-programs/README.md)
is superseded; zero work targets legacy Program v13.

## Cutover Discipline

1. **Clean-slate v4 on `main`:** Legacy v3 Python layers were purged (`v3-reference`
   git tag preserved); `M7 -> M8` builds cleanly on v4.
2. **Zero-ratchet invariant:** `platform/tests/architecture/test_v4_invariants.py`
   enforces `v4_ratchet_baseline.json == {}` (`0`) and `LEGACY_DSM_ALLOWLIST == 0`.
3. **Behavioral parity:** Cover C5/C6/C7, file/Git completion, exact-subject Human
   Review, and ADLC journeys with fresh v4 tests as `M7 -> M8` land.

```text
  [DONE] M0..M6 (DP1..DP9 + RE-09/RE-10) ──▶ [NEXT] M7 (1:1 Product UI) ──▶ M8 (Remote+Release)
```

## Completed Milestones (`M0 -> M6`)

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
  `lumora/admissions/subscriptions/` (cron/webhook/stream `Subscription`, owner-scoped `svc:*`
  + revision-pinned delegation, HMAC `event_id` binding, `SubscriptionTriggerRunner`,
  `/api/subscriptions`), `lumora/policy/` (`AdmissionPolicy`, `PolicyPresets`, Ed25519 Tier-2
  zero-import loader), `lumora/executions/gateway/` (deadline-clamped occurrence-scoped
  `AttemptToken`, durable `MongoAttemptStateStore` with gap-free `ControlEnvelope` downlink &
  cross-instance sealed taints, fail-closed `EgressAuthProxy`, `ZeroVaultExecutionDispatcher` +
  `ZeroVaultProcessExecutor` over RE-09 framed stdin, `ArtifactWorkflowCredentialAdapter`),
  Zero-Vault `bootstrap/receiver.py` (pre-exec auth, monotonic deadline, Tier-2 sandbox),
  and Zero-Vault Delete Gate. Verified with real Mongo/Redis/ASGI/RE-09/Temporal tests and
  2-pass Astra 6.2 High review & remediation
  ([evidence](evidence/2026-12-06-m6-ingress-policy-zero-vault.md)).

## Active Step: `M7` — 1:1 Product UI Cutover (Developer Cockpit Studio)

- **Build:** Single-surface Developer Cockpit Studio (thin icon activity rail,
  edge-to-edge dot-grid React Flow canvas with in-place `Design | JSON Draft |
  Live Run` mode switch, clickable `MatchRoute` branch & `RuleRoute` bounded-loop
  edges, inline `+ Add Step` schema callable/resource picker, hairline contextual
  right inspector, floating canvas/budget HUD, `Cmd+K`, unified `Action Inbox`,
  4-tab `Library` `Programs | Operations | Resources | My Connections`, `Triggers`,
  typed configurable-baseUrl `ControlPlaneClient`), thin `/api/admissions`
  list/execute/approvals endpoints, inline `.probe()`, OAuth 3LO Connect,
  drift/republish, resumable `step.uid#visit` overlays & budget meters (**C8 UI**).
- **Delete Gate:** Delete `ConditionalRouteEditor.tsx`, `ElementContracts.tsx`,
  `ResourceCategory` pickers, legacy `AgentRepository`/`AgenticTemplates`/`ScheduledWorkflows`.
- **Verify:** `tsc`, `vite build`, API contract checks, full browser E2E journey.

## Remaining Milestone (`M8`)

- **`M8` — Remote Matrix & Release Acceptance (**C9 + C10**):**
  - *Build & Verify:* Rebuild matched Control Plane, Temporal worker, and
    Zero-Vault K8s/OpenShell images + Helm wiring; pass Local/Temporal x
    Thread/Process/K8s/OpenShell matrix + adverse cleanup + ADLC E2E; assert
    ratchet is **empty (`0`)**; audit every `ADR-0001..0003` clause in
    `docs/evidence/`. Prune remaining legacy doc sections & skills.
