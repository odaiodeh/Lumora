# Lumora: Current Status

Snapshot: 2026-12-03. **M0 (Freeze)**, **M1 (SDK & Catalog)**, and **M2 (Resources & Probes)**
are complete; [plan](plan.md) and [frozen ADRs](architecture/adr/README.md) govern `M3 -> M8`.

## Active Migration State

```text
  [M0..M2: DONE] Freeze -> SDK/Catalog -> Resources/Probes ──▶ [M3: NEXT] Ops + RE-10
                                                                       │
  M8 (Remote/Release) ◀── M7 (1:1 UI) ◀── M6 (Zero-Vault+RE09) ◀── M5 ◀── M4 (BIG DELETE)
```

- **Constitutional ADRs Frozen:** [ADR-0001](architecture/adr/0001-v4-program-model-and-runtime.md)
  (`K-01..K-12`), [ADR-0002](architecture/adr/0002-trust-connections-and-zero-vault.md)
  (`S-01..S-06`), and [ADR-0003](architecture/adr/0003-hierarchical-execution-budgets.md)
  (`B-01..B-05`).
- **M1 Landed (`DP1 || DP2`):** Pure `lumora/sdk/` (zero `lumora.*` or external SDK imports,
  `__all__` locked) and `lumora/catalog/` (unified Tier-1/Tier-2 loader, `ShapeRuleEngine`,
  `ContractAdapterEngine`, signed Tier-2 isolation). Passed Astra 6.2 Adversarial Review.
- **M2 Landed (`DP3`):** `lumora/resources/` (UUID `Ref[P]`, `AsyncExitStack` DAG builder with
  `ATTEMPT_SHARED`/`EDGE_ISOLATED`, `.probe()`, `SecretCipher` sealing, `ResourcePublicView`,
  distributed-lease `MongoResourceStore`, DNS-pinned `HttpxClientPool`, sandboxed
  `SubprocessSshTransport`, production `/api/resources?provides=`), moved host helpers to
  `lumora/operations/host/`, and ported all 8 Resource plugins (`auth`, `openai`,
  `openai_compatible`, `gemini`, `mcp`, `retrieval`, `ssh`, `openshift`).
- **Clean-Slate v3 Purge (post-`M2`):** Purged all superseded v3 Python layers
  (`lumora/elements/`, legacy `lumora/resources/*`, v3 graph/coordinator hosts,
  unported v3 plugins, legacy `services/{actions,auth,interactions,scheduling,templates}`,
  and obsolete v3 tests) while preserving full v3 reference history at git tag
  `v3-reference` and keeping all retained `lumora/services/*` green. Promoted
  canonical `api/resources.py` and `plugins/*/plugin.py`. Both `LEGACY_DSM_ALLOWLIST`
  and `v4_ratchet_baseline.json` are now **empty (`0`)**.
- **Companion Run Engine Seam Gate (`RE-10`):** Local `run-engine` is at `6039344` without
  **RE-10** (`max_attempts` + 3-state `DispatchPhase`). Paused at Section 12 gate before `M3`.

## Current `main` Baseline vs. v4 Target

| Layer | Current `main` Status | Target (`ADR-0001..0003`) | Milestone |
| --- | --- | --- | --- |
| SDK & Catalog | **v4 Landed:** `lumora.sdk` + `lumora.catalog` | `lumora.sdk` + `lumora.catalog` (`ShapeRule`) | `M1` DONE |
| Resources | **v4 Landed:** UUID `Ref[P]`, `.probe()`, `?provides=` | UUID `Ref[P]`, `AsyncExitStack`, `.probe()`, `ToolSource` | `M2` DONE |
| Operations | Clean slate; `operations/host/` ready; awaiting **RE-10** | Fail-closed `Effects`/`Mediation` + **RE-10** | `M3` NEXT |
| Programs | Clean slate (`ProgramRef` stub); ready for `M4` | `ProgramRuntime` + `lumora.graph@1` + `RevisionManifest` | `M4` |
| Auth & Budgets | Clean slate (`WorkBudget` retained); ready for `M5` | `AdmitExecution`, `My Connections`, micro-USD `BudgetLedger` | `M5` |
| Isolation | Clean slate (legacy receiver deleted); awaiting **RE-09** | Zero-Vault Receiver + **RE-09** + `AttemptGateway` | `M6` |
| UI | Legacy editor; picker routed via v3 editor routes | 4-tab Library, schema pickers, overlays, budget meters | `M7` |
| Remote/Release | v13 images & partial remote scope | Matched Zero-Vault K8s/OpenShell matrix, ratchet `== 0` | `M8` |

## Preserved Product Baselines (Port Before M4 Deletion)

Earlier checkpoints remain valid evidence for their tested snapshots and define
product behavior that MUST pass on v4 before M4 deletes v3 hosts:
- **C1–C7 (`2026-11-11..14`):** Contract discovery, reviewer dependencies,
  result routing, mixed delivery, ADLC review recovery, occurrences, nested
  authoring, and inline controls ([evidence index](evidence/README.md)).
- **Completion & Live ADLC (`2026-11-08`):** File/Git completion contracts,
  exact-subject Human Review, independent verification, and retained artifacts.
- **Superseded Plan:** [coordinator-programs/README.md](architecture/coordinator-programs/README.md)
  is superseded by `ADR-0001`; C8–C10 carry into `M4`, `M7`, and `M8`.

## External Dependencies & Formats

- **Run Engine baseline:** `60393440efd3876cd6c81e0b013e8bf6d9167659`
  (**RE-10** required for `M3`, **RE-09** required for `M6` — see
  [integrations/README.md](../integrations/README.md)).
- **Legacy formats remaining (deleted at `M4`–`M6`):** request v10, Program v13,
  state v4, elements v4, scheduled admission v2, bundle v2.

## Maintenance

Keep `docs/status.md <= 100` lines, `docs/plan.md <= 120` lines,
`docs/evidence/README.md <= 80` lines, and `docs/architecture/adr/README.md <= 60`
lines (enforced automatically by `platform/tests/architecture/test_v4_invariants.py`).
