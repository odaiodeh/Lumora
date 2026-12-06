# Lumora: Current Status

Snapshot: 2026-12-06. **M0 (Freeze)** through **M6 (Ingress, Policy & Zero-Vault —
`DP8 -> DP9` + Run Engine `RE-09`)** are complete; [plan](plan.md) and
[frozen ADRs](architecture/adr/README.md) govern `M7 -> M8`.

## Active Migration State

```text
  [M0..M6: DONE] Freeze -> SDK/Cat -> Res -> Ops -> Programs -> Auth/Budgets -> Zero-Vault
                                                                                    │
  M8 (Remote/Release) ◀───────────────────────────────── [M7: NEXT] 1:1 Product UI ─┘
```

- **Constitutional ADRs Frozen:** [ADR-0001](architecture/adr/0001-v4-program-model-and-runtime.md)
  (`K-01..K-12`), [ADR-0002](architecture/adr/0002-trust-connections-and-zero-vault.md)
  (`S-01..S-06`), and [ADR-0003](architecture/adr/0003-hierarchical-execution-budgets.md)
  (`B-01..B-05`).
- **M1–M4 Landed (`DP1..DP6` + `RE-10` + BIG DELETE GATE):** Pure `lumora/sdk/`, unified
  `lumora/catalog/`, `lumora/resources/` (UUID `Ref[P]`, `AsyncExitStack` DAG, `.probe()`,
  `MongoResourceStore`, DNS-pinned `HttpxClientPool`, sandboxed `SubprocessSshTransport`),
  `lumora/operations/` (`OperationInvoker`, fail-closed `Effects`/`Mediation`, `TaintRedactor`,
  10 plugins), `lumora/programs/` (`LocalProgramRuntime` & `RunEngineProgramRuntime`,
  `lumora.graph@1`, `RevisionManifest`, `MongoProgramStore`, C8 occurrences, ADLC/Review/Verification
  plugins), and full v3 purge ([M3–M4 evidence](evidence/2026-12-06-m3-m4-operations-programs.md)).
- **M5 Landed (`DP7`):** Uncoupled `lumora/connections/` (`OAuthAppRegistry`, `My Connections`,
  `CredentialBroker` with Redis single-flight + CAS fencing, Jira 3LO `OWNER`/`CALLER`) and
  `lumora/budgets/` (exact integer micro-USD `BudgetLedger`, monotonic chains, 3-phase
  Reserve/Top-Up/Settle, `OUTCOME_UNKNOWN` holds, workflow-time deadlines) behind unified
  `lumora/admissions/` (`AdmitExecution`, `AdmissionRecord`, `AdmittedExecutionRunner`)
  ([M5 evidence](evidence/2026-12-06-m5-admission-connections-budgets.md)).
- **M6 Landed (`DP8 -> DP9` + `RE-09`, ZERO-VAULT DELETE GATE):** `lumora/admissions/subscriptions/`
  (cron/webhook/stream `Subscription`, `svc:*` owner-scoped + revision-pinned delegation, HMAC
  `event_id` binding, `SubscriptionTriggerRunner`, `/api/subscriptions`), `lumora/policy/`
  (fail-closed `AdmissionPolicy`, `PolicyPresets`, Ed25519 Tier-2 zero-import manifest loader),
  `lumora/executions/gateway/` (deadline-clamped occurrence-scoped `AttemptToken`, durable
  `MongoAttemptStateStore` with gap-free `ControlEnvelope` downlink & cross-instance sealed taints,
  fail-closed `EgressAuthProxy`, `ZeroVaultExecutionDispatcher` + `ZeroVaultProcessExecutor` over
  RE-09 framed stdin, `ArtifactWorkflowCredentialAdapter`), Zero-Vault `bootstrap/receiver.py`
  (pre-exec auth, monotonic deadline, Tier-2 sandbox path), and Zero-Vault Delete Gate
  ([M6 evidence](evidence/2026-12-06-m6-ingress-policy-zero-vault.md)).

## Current `main` Baseline vs. v4 Target

| Layer | Current `main` Status | Target (`ADR-0001..0003`) | Milestone |
| --- | --- | --- | --- |
| SDK & Catalog | **v4 Landed:** `lumora.sdk` + `lumora.catalog` | `lumora.sdk` + `lumora.catalog` (`ShapeRule`) | `M1` DONE |
| Resources | **v4 Landed:** UUID `Ref[P]`, `.probe()`, `?provides=` | UUID `Ref[P]`, `AsyncExitStack`, `.probe()`, `ToolSource` | `M2` DONE |
| Operations | **v4 Landed:** `OperationInvoker` + **RE-10** + 10 plugins | Fail-closed `Effects`/`Mediation` + **RE-10** | `M3` DONE |
| Programs | **v4 Landed:** `ProgramRuntime`, `lumora.graph@1`, lockfiles | `ProgramRuntime` + `lumora.graph@1` + `RevisionManifest` | `M4` DONE |
| Auth & Budgets | **v4 Landed:** `AdmitExecution`, `My Connections`, `BudgetLedger` | `AdmitExecution`, `My Connections`, micro-USD `BudgetLedger` | `M5` DONE |
| Isolation | **v4 Landed:** Subscriptions, Policy, `AttemptGateway` + **RE-09** | Zero-Vault Receiver + **RE-09** + `AttemptGateway` | `M6` DONE |
| UI | Legacy editor; backend `/api/{resources,callables,programs,connections,admissions,budgets,subscriptions}` ready | 4-tab Library, schema pickers, overlays, budget meters | `M7` NEXT |
| Remote/Release | Local/Temporal/Process RE-09 verified; K8s/OpenShell images pending | Matched Zero-Vault K8s/OpenShell matrix, ratchet `== 0` | `M8` |

## External Dependencies & Formats

- **Run Engine verified baseline:** `f9dbca150c3dab3e4054ca56a6c242e7dbbf0f99`
  (**RE-10** verified in `M3`–`M5`; **RE-09** `attempt_envelope` verified in `M6` — see
  [integrations/README.md](../integrations/README.md)).
- **Ratchet & DSM:** `v4_ratchet_baseline.json == {}` (`0`), `LEGACY_DSM_ALLOWLIST == 0`.
  Zero legacy v3 formats or receiver vault credentials remain in Control Plane or receiver.

## Maintenance

Keep `docs/status.md <= 100` lines, `docs/plan.md <= 120` lines,
`docs/evidence/README.md <= 80` lines, and `docs/architecture/adr/README.md <= 60`
lines (enforced automatically by `platform/tests/architecture/test_v4_invariants.py`).
