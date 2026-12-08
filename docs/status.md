# Lumora: Current Status

Snapshot: 2026-12-08. **M0 (Freeze)** through **M8 (Remote Matrix & Release Acceptance)**
are complete on `main`! [plan](plan.md) and [frozen ADRs](architecture/adr/README.md)
(`ADR-0001..0003`) are fully satisfied with `v4_ratchet_baseline.json == {}` (`0`) and
`LEGACY_DSM_ALLOWLIST == 0`.

## Release State (`v4-Final` Complete)

```text
  [M0..M6: DONE] Freeze -> SDK/Cat -> Res -> Ops -> Programs -> Auth/Budgets -> Zero-Vault
                                                                                    │
  [M8: DONE] Remote Matrix & Release Acceptance ◀── [M7: DONE] Cockpit Studio UI ───┘
```

- **Constitutional ADRs Frozen & Audited:** [ADR-0001](architecture/adr/0001-v4-program-model-and-runtime.md)
  (`K-01..K-12`), [ADR-0002](architecture/adr/0002-trust-connections-and-zero-vault.md)
  (`S-01..S-06`), and [ADR-0003](architecture/adr/0003-hierarchical-execution-budgets.md)
  (`B-01..B-05`) — all 23 clauses verified in
  [M8 evidence](evidence/2026-12-07-m8-remote-matrix-and-release-acceptance.md).
- **M1–M4 Landed (`DP1..DP6` + `RE-10` + BIG DELETE GATE):** Pure `lumora/sdk/`, unified
  `lumora/catalog/`, `lumora/resources/`, `lumora/operations/`, `lumora/programs/`,
  `lumora.graph@1`, `RevisionManifest`, C8 occurrences, ADLC/Review/Verification plugins
  ([M3–M4 evidence](evidence/2026-12-06-m3-m4-operations-programs.md)).
- **M5–M6 Landed (`DP7 -> DP9` + `RE-09`, ZERO-VAULT DELETE GATE):** Uncoupled
  `lumora/connections/` (`My Connections` + Redis single-flight) and `lumora/budgets/`
  (exact micro-USD `BudgetLedger`), `lumora/admissions/` + `subscriptions/`, `lumora/policy/`
  (Ed25519 Tier-2 zero-import loader), single `AttemptGateway`, `EgressAuthProxy`, and
  Zero-Vault `bootstrap/receiver.py`
  ([M5](evidence/2026-12-06-m5-admission-connections-budgets.md),
  [M6](evidence/2026-12-06-m6-ingress-policy-zero-vault.md)).
- **M7 Landed (1:1 Product UI Cutover):** Clean-slate 6-layer DSM Developer Cockpit Studio
  in `ui/client/src/` (`@xyflow/react`, Zod v4, `ControlPlaneClient`, `Design | JSON Draft |
  Live Run`, 4-tab Library, Action Inbox, Triggers, `Cmd+K`)
  ([M7 evidence](evidence/2026-12-06-m7-product-ui-cutover.md)).
- **M8 Landed (Remote Matrix & Release Acceptance — `C9 + C10` + `RE-09b/RE-11`):** Unified
  admitted Local & Temporal runs onto `RunEngineProgramRuntime` with `RE-09b` step-lease fencing,
  `RE-11` worker-side `ProfileResolver` (zero `ExecutorConfig` in Temporal history), child-owned
  environments, durable Claim-Check (`MongoBlobStore` / `FileBlobStore`), and slim `compose_worker`;
  named environments & `GET /api/execution-profiles` wired into Programs & Studio UI (8 live Chrome
  journeys); rebuilt & SHA-256 verified Control Plane, Worker, UI & Zero-Vault K8s/OpenShell
  images; Helm aligned; 8-cell `{Local, Temporal} x {Thread, Process, K8s, OpenShell}` matrix,
  shared/child-owned envs, RE-09 Zero-Vault + EgressAuthProxy + named-env Claim-Check spill +
  B-04 cancel `HELD_OUTCOME_UNKNOWN` + Temporal `Replayer` verified live; 513/513 Python tests
  + 4/4 live remote E2E passing (**517/517**)
  ([M8 evidence](evidence/2026-12-07-m8-remote-matrix-and-release-acceptance.md)).

## `v4-Final` Verification Matrix

| Layer | `main` Status | Target (`ADR-0001..0003`) | Milestone |
| --- | --- | --- | --- |
| SDK & Catalog | **v4 Complete:** `lumora.sdk` + `lumora.catalog` | `lumora.sdk` + `lumora.catalog` (`ShapeRule`) | `M1` DONE |
| Resources | **v4 Complete:** UUID `Ref[P]`, `.probe()`, `?provides=` | UUID `Ref[P]`, `AsyncExitStack`, `.probe()` | `M2` DONE |
| Operations | **v4 Complete:** `OperationInvoker` + **RE-10** + 10 plugins | Fail-closed `Effects`/`Mediation` + **RE-10** | `M3` DONE |
| Programs | **v4 Complete:** `ProgramRuntime`, `lumora.graph@1`, lockfiles | `ProgramRuntime` + `lumora.graph@1` + `RevisionManifest` | `M4` DONE |
| Auth & Budgets | **v4 Complete:** `AdmitExecution`, `My Connections`, `BudgetLedger` | `AdmitExecution`, `My Connections`, micro-USD `BudgetLedger` | `M5` DONE |
| Isolation | **v4 Complete:** Subscriptions, Policy, `AttemptGateway` + **RE-09** | Zero-Vault Receiver + **RE-09** + `AttemptGateway` | `M6` DONE |
| UI | **v4 Complete:** 6-layer DSM Cockpit Studio + Environments + Live Run | 4-tab Library, schema pickers, overlays, budget meters | `M7` DONE |
| Remote/Release | **v4 Complete:** 8-cell matrix, Zero-Vault K8s/OS, Helm, 23/23 ADRs | Matched Zero-Vault K8s/OpenShell matrix, ratchet `== 0` | `M8` DONE |

## External Dependencies & Invariants

- **Run Engine verified baseline:** `35d00a4a9b875a4cd63cc362eec9567035bad268`
  (**RE-09**, **RE-09b**, **RE-10**, & **RE-11** verified live across Local, Temporal, K8s &
  OpenShell — see [integrations/README.md](../integrations/README.md)).
- **Ratchet & DSM:** `v4_ratchet_baseline.json == {}` (`0`), `LEGACY_DSM_ALLOWLIST == 0`.
  Zero legacy v3 code, UI modules, or dead dependencies remain.

## Maintenance

Keep `docs/status.md <= 100` lines, `docs/plan.md <= 120` lines,
`docs/evidence/README.md <= 80` lines, and `docs/architecture/adr/README.md <= 60`
lines (enforced automatically by `platform/tests/architecture/test_v4_invariants.py`).
