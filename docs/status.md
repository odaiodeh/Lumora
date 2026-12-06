# Lumora: Current Status

Snapshot: 2026-12-06. **M0 (Freeze)** through **M5 (Admission, `My Connections` &
`ExecutionBudget` — `DP7`)** are complete; [plan](plan.md) and
[frozen ADRs](architecture/adr/README.md) govern `M6 -> M8`.

## Active Migration State

```text
  [M0..M5: DONE] Freeze -> SDK/Cat -> Res -> Ops+RE10 -> Programs/Lockfiles -> Auth/Budgets
                                                                                  │
  M8 (Remote/Release) ◀── M7 (1:1 UI) ◀────────────────── [M6: NEXT] Zero-Vault+RE09
```

- **Constitutional ADRs Frozen:** [ADR-0001](architecture/adr/0001-v4-program-model-and-runtime.md)
  (`K-01..K-12`), [ADR-0002](architecture/adr/0002-trust-connections-and-zero-vault.md)
  (`S-01..S-06`), and [ADR-0003](architecture/adr/0003-hierarchical-execution-budgets.md)
  (`B-01..B-05`).
- **M1–M2 Landed (`DP1..DP3`) + Clean-Slate Purge:** Pure `lumora/sdk/`, unified
  `lumora/catalog/` (`ShapeRule`, `ContractAdapter`, signed Tier-2), `lumora/resources/`
  (UUID `Ref[P]`, `AsyncExitStack` DAG, `.probe()`, `SecretCipher`, `MongoResourceStore`,
  DNS-pinned `HttpxClientPool`, sandboxed `SubprocessSshTransport`), 8 Resource plugins,
  and full v3 purge (`v3-reference` tag preserved; `v4_ratchet_baseline.json == 0`,
  `LEGACY_DSM_ALLOWLIST == 0`).
- **M3 Landed (`DP4` + Run Engine `RE-10`):** `lumora/operations/` (`OperationInvoker`,
  fail-closed `Effects`/`Mediation` + RE-10 `DispatchPhase`/`max_attempts=1`,
  `TaintRedactor`, `ToolSelectionResolver`, `LocalSubprocessRunner`, `LocalWorkspaceFiles`),
  10 pure-SDK Operation plugins, and `/api/callables` + `/api/operations`.
- **M4 Landed (`DP5 -> DP6`, BIG DELETE GATE):** Unified `LocalProgramRuntime` &
  `RunEngineProgramRuntime` (zero `runengine.programs.graph`), built-in `lumora.graph@1`,
  `lumora.{map,repeat,choose,wait}@1`, `programs/revisions/` (non-secret `RevisionManifest`,
  drift, republish, adoption), `MongoProgramStore`, C8 `OccurrenceRecorder`/`OccurrenceRegistry`,
  and ported `adlc`, `adlc_git`, `human_review.gate@1`, `verification.gate@1`, `agents.loop@1`
  ([M3–M4 evidence](evidence/2026-12-06-m3-m4-operations-programs.md)).
- **M5 Landed (`DP7`):** Uncoupled peers `lumora/connections/` (`OAuthAppRegistry`,
  `My Connections`, `CredentialBroker` with Redis single-flight + atomic `pending_refresh` +
  CAS fencing + `NEEDS_REAUTH`, `OWNER`/`CALLER`, Jira 3LO `auth.jira_oauth@1`, remote-denied
  until M6) and `lumora/budgets/` (exact integer micro-USD `BudgetLedger`, monotonic chains,
  3-phase Reserve/Top-Up/Settle, `OUTCOME_UNKNOWN` holds, `FAIL_FAST`/`GRACEFUL`, workflow-time
  deadlines) unified behind `lumora/admissions/` (`AdmitExecution`, tamper-evident
  `AdmissionRecord`, `AdmittedExecutionRunner`), `/api/{connections,admissions,budgets}`, and
  M5 Delete Gate (`services/access/admission.py` & `consent.py` removed). Completed 2-pass
  Astra 6.2 High review & remediation ([M5 evidence](evidence/2026-12-06-m5-admission-connections-budgets.md)).

## Current `main` Baseline vs. v4 Target

| Layer | Current `main` Status | Target (`ADR-0001..0003`) | Milestone |
| --- | --- | --- | --- |
| SDK & Catalog | **v4 Landed:** `lumora.sdk` + `lumora.catalog` | `lumora.sdk` + `lumora.catalog` (`ShapeRule`) | `M1` DONE |
| Resources | **v4 Landed:** UUID `Ref[P]`, `.probe()`, `?provides=` | UUID `Ref[P]`, `AsyncExitStack`, `.probe()`, `ToolSource` | `M2` DONE |
| Operations | **v4 Landed:** `OperationInvoker` + **RE-10** + 10 plugins | Fail-closed `Effects`/`Mediation` + **RE-10** | `M3` DONE |
| Programs | **v4 Landed:** `ProgramRuntime`, `lumora.graph@1`, lockfiles | `ProgramRuntime` + `lumora.graph@1` + `RevisionManifest` | `M4` DONE |
| Auth & Budgets | **v4 Landed:** `AdmitExecution`, `My Connections`, `BudgetLedger` | `AdmitExecution`, `My Connections`, micro-USD `BudgetLedger` | `M5` DONE |
| Isolation | Clean slate; **RE-09** ready in `run-engine` `f9dbca1` | Zero-Vault Receiver + **RE-09** + `AttemptGateway` | `M6` NEXT |
| UI | Legacy editor; backend `/api/{resources,callables,programs,connections,admissions,budgets}` ready | 4-tab Library, schema pickers, overlays, budget meters | `M7` |
| Remote/Release | v13 images & partial remote scope | Matched Zero-Vault K8s/OpenShell matrix, ratchet `== 0` | `M8` |

## External Dependencies & Formats

- **Run Engine verified baseline:** `f9dbca150c3dab3e4054ca56a6c242e7dbbf0f99`
  (**RE-10** verified in `M3`/`M4`/`M5`; **RE-09** ready for `M6` — see
  [integrations/README.md](../integrations/README.md)).
- **Legacy formats remaining (deleted at `M6`):** request v10, scheduled admission v2.
  (Program v13, state v4, elements v4, bundle v2, `lumora.elements`,
  `runengine.programs.graph`, and `services/access/admission.py` are completely eliminated.)

## Maintenance

Keep `docs/status.md <= 100` lines, `docs/plan.md <= 120` lines,
`docs/evidence/README.md <= 80` lines, and `docs/architecture/adr/README.md <= 60`
lines (enforced automatically by `platform/tests/architecture/test_v4_invariants.py`).
