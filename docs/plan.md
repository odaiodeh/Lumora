# Lumora: Release Plan (`v4-Final` Migration `M0 -> M8` — Complete)

Updated: 2026-12-07. Read [status](status.md) and [frozen ADRs](architecture/adr/README.md)
(`ADR-0001..0003`) before coding. [coordinator-programs/README.md](architecture/coordinator-programs/README.md)
is superseded; zero work targets legacy Program v13.

## Release Invariants

1. **Clean-slate v4-Final on `main`:** All milestones `M0 -> M8` are complete; legacy v3
   Python, UI, docs, and skills are purged (`v3-reference` git tag preserved).
2. **Zero-ratchet invariant:** `platform/tests/architecture/test_v4_invariants.py`
   enforces `v4_ratchet_baseline.json == {}` (`0`) and `LEGACY_DSM_ALLOWLIST == 0`.
3. **Behavioral parity:** Full v4 conformance across C5–C10, ADLC + exact-subject Human
   Review + independent Verification, 8-journey Studio Chrome E2E, and 8-cell remote matrix.

```text
  [DONE] M0..M7 (DP1..DP9 + RE-09/RE-10 + Studio UI) ──▶ [DONE] M8 (Remote Matrix & Release)
```

## Completed Milestones (`M0 -> M8`)

- **`M0` — Freeze & Hygiene:** Frozen `ADR-0001..0003`, renamed `services/connections`
  -> `infrastructure/clients`, seeded `test_v4_invariants.py` ratchet & RE-09/RE-10 specs.
- **`M1` — SDK & Catalog (`DP1 || DP2`):** Pure `lumora/sdk/` + `lumora/catalog/`
  (Tier-1/Tier-2 loader, `ShapeRuleEngine`, `ContractAdapterEngine`).
- **`M2` + Legacy Purge (`DP3`):** `lumora/resources/` (`ResourceDagBuilder`,
  `ResourceProbeService`, `ResourceLibraryService`, `MongoResourceStore`, DNS-pinned
  `HttpxClientPool`, sandboxed `SubprocessSshTransport`), canonical `/api/resources`,
  8 Resource plugins, full v3 purge (`ratchet == 0`, `DSM allowlist == 0`).
- **`M3` — Operations & Safe Delivery (`DP4` + `RE-10`):** `lumora/operations/`
  (`OperationInvoker`, RE-10 `DispatchPhase`/`max_attempts=1`, `MediationGate`,
  `TaintRedactor`, `ToolSelectionResolver`, `LocalSubprocessRunner`, `LocalWorkspaceFiles`),
  10 Operation plugins, `/api/callables` + `/api/operations`.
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
  Zod v4, configurable-baseUrl `ControlPlaneClient`, `ResumableExecutionStream`), unified
  `Design | JSON Draft | Live Run` spatial graph, clickable `MatchRoute`/`RuleRoute` loops,
  4-tab Library, Action Inbox, Triggers, `Cmd+K`, automated UI DSM guards, and live headless
  Chrome E2E verification ([evidence](evidence/2026-12-06-m7-product-ui-cutover.md)).
- **`M8` — Remote Matrix & Release Acceptance (`C9 + C10`):** Named environments &
  `GET /api/execution-profiles` wired through Control Plane, Run Engine & Studio UI (8 live
  Chrome journeys); rebuilt & SHA-256 verified Control Plane, Worker, UI & Zero-Vault
  K8s/OpenShell images; Helm charts aligned; live 8-cell `{Local, Temporal} x {Thread,
  Process, K8s, OpenShell}` matrix, shared envs, child `environment_imports`, borrower
  non-deletion, RE-09 Zero-Vault live `AttemptGateway` + `EgressAuthProxy` + taint redaction
  + adverse cleanup + Temporal `Replayer`; 492/492 Python + 3/3 remote E2E passing; full-repo
  dead-code audit, legacy doc/skill pruning & clause-by-clause `ADR-0001..0003` audit
  ([evidence](evidence/2026-12-07-m8-remote-matrix-and-release-acceptance.md)).

## Post-Release Follow-Ups (Explicitly Deferred)

- Run `--strict-sandbox-filesystem` Landlock verification on a Landlock-capable Linux host.
- Execute opt-in `--live-coding` paid provider verification when explicitly authorized.
- Roll out aligned `infra/helm/` charts to a staging/production Kubernetes cluster.
