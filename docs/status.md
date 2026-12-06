# Lumora: Current Status

Snapshot: 2026-12-06. **M0 (Freeze)** through **M4 (Programs, `lumora.graph@1`,
`RevisionManifest` & Big Delete Gate)** are complete; [plan](plan.md) and
[frozen ADRs](architecture/adr/README.md) govern `M5 -> M8`.

## Active Migration State

```text
  [M0..M4: DONE] Freeze -> SDK/Cat -> Res -> Ops+RE10 -> Programs/Graph/Lockfiles
                                                                      │
  M8 (Remote/Release) ◀── M7 (1:1 UI) ◀── M6 (Zero-Vault+RE09) ◀── [M5: NEXT] Auth/Budgets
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
  10 pure-SDK Operation plugins (`web`, `git`, `github_actions`, `codex`, `claude`, `a2a`,
  `agents`, `artifacts`, `human_review`, `verification`), and `/api/callables` + `/api/operations`.
  Passed 2-pass Astra 6.2 High Adversarial Review Gate.
- **M4 Landed (`DP5 -> DP6`, BIG DELETE GATE):** Unified `LocalProgramRuntime` &
  `RunEngineProgramRuntime` (zero `runengine.programs.graph`), built-in `lumora.graph@1`
  (`CallStep`, 3-scope state, lexical writes, `MatchRoute`/`RuleRoute`, `JoinPolicy.ACTIVE`,
  reducible loops, Claim-Check `FileBlobStore`), `lumora.{map,repeat,choose,wait}@1`,
  `programs/revisions/` (100% non-secret `RevisionManifest`, drift, republish, adoption,
  Tier-2 publishing), `MongoProgramStore`, C8 `OccurrenceRecorder`/`OccurrenceRegistry`
  at `/api/executions/{execution_id}/occurrences`, and ported `adlc`, `adlc_git`,
  `human_review.gate@1`, `verification.gate@1`, `agents.loop@1`. Passed
  2-pass Astra 6.2 High Adversarial Review Gate ([M3–M4 evidence](evidence/2026-12-06-m3-m4-operations-programs.md)).

## Current `main` Baseline vs. v4 Target

| Layer | Current `main` Status | Target (`ADR-0001..0003`) | Milestone |
| --- | --- | --- | --- |
| SDK & Catalog | **v4 Landed:** `lumora.sdk` + `lumora.catalog` | `lumora.sdk` + `lumora.catalog` (`ShapeRule`) | `M1` DONE |
| Resources | **v4 Landed:** UUID `Ref[P]`, `.probe()`, `?provides=` | UUID `Ref[P]`, `AsyncExitStack`, `.probe()`, `ToolSource` | `M2` DONE |
| Operations | **v4 Landed:** `OperationInvoker` + **RE-10** + 10 plugins | Fail-closed `Effects`/`Mediation` + **RE-10** | `M3` DONE |
| Programs | **v4 Landed:** `ProgramRuntime`, `lumora.graph@1`, lockfiles | `ProgramRuntime` + `lumora.graph@1` + `RevisionManifest` | `M4` DONE |
| Auth & Budgets | Clean slate (`WorkBudget` retained); ready for `M5` | `AdmitExecution`, `My Connections`, micro-USD `BudgetLedger` | `M5` NEXT |
| Isolation | Clean slate; **RE-09** ready in `run-engine` `f9dbca1` | Zero-Vault Receiver + **RE-09** + `AttemptGateway` | `M6` |
| UI | Legacy editor; backend `/api/{resources,callables,programs}` ready | 4-tab Library, schema pickers, overlays, budget meters | `M7` |
| Remote/Release | v13 images & partial remote scope | Matched Zero-Vault K8s/OpenShell matrix, ratchet `== 0` | `M8` |

## External Dependencies & Formats

- **Run Engine verified baseline:** `f9dbca150c3dab3e4054ca56a6c242e7dbbf0f99`
  (**RE-10** verified in `M3`/`M4`; **RE-09** ready for `M6` — see
  [integrations/README.md](../integrations/README.md)).
- **Legacy formats remaining (deleted at `M5`–`M6`):** request v10, scheduled admission v2.
  (Program v13, state v4, elements v4, bundle v2, `lumora.elements`, and
  `runengine.programs.graph` are completely eliminated.)

## Maintenance

Keep `docs/status.md <= 100` lines, `docs/plan.md <= 120` lines,
`docs/evidence/README.md <= 80` lines, and `docs/architecture/adr/README.md <= 60`
lines (enforced automatically by `platform/tests/architecture/test_v4_invariants.py`).
