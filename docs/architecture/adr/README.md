# Lumora Architecture Decision Records (ADRs)

Constitutional, immutable architecture decisions for the **v4-Final** Lumora
platform. Every clause carries a stable ID (`K-*`, `S-*`, `B-*`) verified by
`platform/tests/architecture/test_v4_invariants.py`.

> **Disambiguation:** Files in `docs/architecture/adr/` are numbered platform
> constitutional records (`0001-..`). Feature design reviews generated from
> `.cursor/files/ADR - Architecture Review Template.md` live in `docs/designs/`.

## Index

| ADR | Status | Scope | Clauses |
| --- | --- | --- | --- |
| [0001](0001-v4-program-model-and-runtime.md) | Accepted | Program model, runtime, UI, RE-09/RE-10 | `K-01..K-12` |
| [0002](0002-trust-connections-and-zero-vault.md) | Accepted | Trust tiers, My Connections, Zero-Vault | `S-01..S-06` |
| [0003](0003-hierarchical-execution-budgets.md) | Accepted | Micro-USD BudgetLedger & deadlines | `B-01..B-05` |

## Acyclic Dependency DAG

```text
  ╔════════════════════════════════════════════════════════════════════╗
  ║  ADR-0001: Program Model, Runtime, 1:1 UI & Run Engine Seams       ║
  ║  • 7 Core Concepts, 3 Platform Records, lumora.graph@1, RE-09/10   ║
  ╚════════════════╤═════════════════════════════════╤═════════════════╝
                   │ depends on                      │ depends on
                   ▼                                 │
  ┌───────────────────────────────────────┐          │
  │  ADR-0002: Trust, Connections &       │          │
  │            Zero-Vault Execution       │          │
  │  • AdmissionPolicy, OAuth Broker,     │          │
  │    AttemptToken, AttemptGateway       │          │
  └────────────────╤──────────────────────┘          │
                   │ depends on (AttemptToken)       │
                   ▼                                 ▼
  ┌────────────────────────────────────────────────────────────────────┐
  │  ADR-0003: Hierarchical Execution Budgets                          │
  │  • Micro-USD BudgetLedger, 3-phase Reserve/Settle, Wall Deadlines  │
  └────────────────────────────────────────────────────────────────────┘
```

## 9x9 Lower-Triangular Build Order (DSM)

| Phase | Domain | Milestone | Depends On |
| --- | --- | --- | --- |
| `DP1 \|\| DP2` | SDK (`@port`, `@contract`) & Catalog | `M1` | `M0` |
| `DP3` | Resources, `Ref[P]`, `AsyncExitStack`, `.probe()` | `M2` | `DP1, DP2` |
| `DP4 + RE-10` | Operations, `Effects`, `Mediation`, `ShapeRule` | `M3` | `DP1..DP3` |
| `DP5 -> DP6` | `ProgramRuntime`, `lumora.graph@1`, `RevisionManifest` | `M4` | `DP1..DP4` |
| `DP7a + DP7b` | `AdmitExecution`, `My Connections`, `BudgetLedger` | `M5` | `DP1..DP6` |
| `DP8 -> DP9 + RE-09` | `Subscription`, `AdmissionPolicy`, Zero-Vault Gateway | `M6` | `DP1..DP7` |

## Governance Rules

- **Immutable:** Never edit an Accepted ADR silently. If reality conflicts with
  a frozen clause, stop and propose a superseding numbered ADR (`ADR-0004`).
- **Budget:** Keep this index `<= 60` lines (asserted by `test_v4_invariants.py`).
