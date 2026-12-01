# Lumora: Current Status

Snapshot: 2026-12-01. **v4-Final Architecture Freeze (`M0`)** is complete;
[plan](plan.md) and [frozen ADRs](architecture/adr/README.md) govern `M1 -> M8`.

## Active Migration State

```text
  [M0: DONE] Freeze & Hygiene ──▶ [M1: NEXT] SDK & Catalog (DP1 || DP2)
                                        │
  M8 ◀── M7 ◀── M6 (Zero-Vault) ◀── M5 ◀── M4 (BIG DELETE) ◀── M3 ◀── M2
```

- **Constitutional ADRs Frozen:** [ADR-0001](architecture/adr/0001-v4-program-model-and-runtime.md)
  (`K-01..K-12`), [ADR-0002](architecture/adr/0002-trust-connections-and-zero-vault.md)
  (`S-01..S-06`), and [ADR-0003](architecture/adr/0003-hierarchical-execution-budgets.md)
  (`B-01..B-05`).
- **Superseded Plan:** [coordinator-programs/README.md](architecture/coordinator-programs/README.md)
  is superseded by `ADR-0001`. Finish zero of C8–C10 against Program v13 /
  native graph lowering; C8 observation, C9 remote placement/cleanup, and C10
  cleanup/doc parity carry directly into `M4`, `M7`, and `M8`.
- **M0 Hygiene Landed:**
  - `lumora/services/connections/` renamed to `lumora/infrastructure/clients/`
    (freeing `lumora/connections/` for `My Connections` + `CredentialBroker`).
  - `ui/README.md` restored from commit `a772c5ed` and linked to `ADR-0001`.
  - Run Engine seams **RE-09** (`attempt_envelope`) and **RE-10**
    (`max_attempts` + `DispatchPhase`) specified under `integrations/`.
  - `.cursor/rules/v4-architecture.md` added (`alwaysApply: true`); corrupted
    `.cursor/skills/` strings repaired; pre-v4 debug skills marked transitional.
  - `platform/tests/architecture/test_v4_invariants.py` seeded with shrinking
    `(location, symbol)` forbidden-pattern ratchet + doc line/link enforcement.

## Current `main` Baseline vs. v4 Target

| Layer | Current `main` (v3 Baseline) | Target (`ADR-0001..0003`) | Milestone |
| --- | --- | --- | --- |
| SDK & Catalog | `lumora.elements`, `ElementRegistry`, `ChildContracts` | `lumora.sdk` + `lumora.catalog` (`ShapeRule`) | `M1` |
| Resources | `ResourceCategory`, `$ref:` strings, `SingleTool`/`McpProxyTool` | UUID `Ref[P]`, `AsyncExitStack`, `.probe()`, `ToolSource` | `M2` |
| Operations | Unconditional retry default; `tools` vs `providers` | Fail-closed `Effects`/`Mediation` + **RE-10** | `M3` |
| Programs | `ProgramCompiler` (`runengine.programs.graph`) + `CustomCoordinatorStrategy` | `ProgramRuntime` + `lumora.graph@1` + `RevisionManifest` | `M4` |
| Auth & Budgets | `services/auth` `AuthHandle`, `WorkBudget` only | `AdmitExecution`, `My Connections`, micro-USD `BudgetLedger` | `M5` |
| Isolation | Receiver Mongo/Redis/vault env; split schedule/event | Zero-Vault Receiver + **RE-09** + `AttemptGateway` + `Subscription` | `M6` |
| UI | `ElementContracts`, `ConditionalRouteEditor` | 4-tab Library, schema pickers, overlays, budget meters | `M7` |
| Remote/Release | v13 images & partial remote scope | Matched Zero-Vault K8s/OpenShell matrix, ratchet `== 0` | `M8` |

## Preserved Product Baselines (Port Before M4 Deletion)

Earlier checkpoints remain valid evidence for their tested snapshots and define
product behavior that MUST pass on v4 before M4 deletes v3 hosts:
- **C1–C7 (`2026-11-11..14`):** Contract discovery, reviewer dependencies,
  result routing, mixed delivery, ADLC review recovery, occurrences, nested
  authoring, and inline controls ([evidence index](evidence/README.md)).
- **Completion & Live ADLC (`2026-11-08`):** File/Git completion contracts,
  exact-subject Human Review, independent verification, and retained artifacts
  after compute removal.
- **Repository & Naming Cutover (`2026-11-09..10`):** Canonical `platform/src/lumora`
  and `platform/src/plugins` layout; `odaiodeh/Lumora` origin.

## External Dependencies & Formats

- **Run Engine baseline:** `60393440efd3876cd6c81e0b013e8bf6d9167659`
  (unchanged externally; **RE-10** required for `M3`, **RE-09** required for `M6`
  — see [integrations/README.md](../integrations/README.md)).
- **Legacy formats on `main` (deleted at `M4`–`M6`):** request v10, Program v13,
  state v4, elements v4, scheduled admission v2, bundle v2.

## Maintenance

Keep `docs/status.md <= 100` lines, `docs/plan.md <= 120` lines,
`docs/evidence/README.md <= 80` lines, and `docs/architecture/adr/README.md <= 60`
lines (enforced automatically by `platform/tests/architecture/test_v4_invariants.py`).
