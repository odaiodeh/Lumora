# Lumora Architecture Overview

> **Normative Source of Truth:** All binding architectural rules live in the
> frozen ADR suite under [docs/architecture/adr/](adr/README.md):
> - [ADR-0001: v4-Final Program Model, Unified Runtime, 1:1 UI & Run Engine Seams](adr/0001-v4-program-model-and-runtime.md) (`K-01..K-12`)
> - [ADR-0002: Trust Tiers, My Connections (OAuth 2.0) & Zero-Vault Execution](adr/0002-trust-connections-and-zero-vault.md) (`S-01..S-06`)
> - [ADR-0003: Hierarchical Execution Budgets & Authoritative Deadlines](adr/0003-hierarchical-execution-budgets.md) (`B-01..B-05`)
>
> This document provides a concise visual overview and tracks **Current `main`
> vs. v4-Final Target** across the `M0 -> M8` migration ([plan](../plan.md)).
> For currently implemented v3 contracts prior to each Deletion Gate, see
> [program-platform-development.md](../program-platform-development.md).

---

## 1. Platform Layered Architecture

```text
                ┌────────────────────────────────────────────────┐
                │            LUMORA 1:1 PRODUCT UI               │
                ├───────────────────────┬────────────────────────┤
                │  4-Tab Library        │  Runtime Views         │
                │  • Programs           │  • Executions Workbench│
                │  • Operations         │  • Reviews Inbox       │
                │  • Resources          │  • Triggers (Cron/Hook)│
                │  • My Connections     │                        │
                └───────────┬───────────┴───────────┬────────────┘
                            │ REST / SSE            │ Auth Session
                            ▼                       ▼
  ╔════════════════════════════════════════════════════════════════════════╗
  ║                    LUMORA CONTROL PLANE (Hexagonal)                    ║
  ║                                                                        ║
  ║  • sdk         Pure plugin declarations (ZERO lumora.* / SDK imports)  ║
  ║  • catalog     Tier-1/Tier-2 loader, registries, declarative ShapeRule ║
  ║  • resources   Saved configs, Ref[P], AsyncExitStack DI, .probe()      ║
  ║  • operations  Invoker, Effects, Mediation, host ports                 ║
  ║  • programs    ProgramRuntime, lumora.graph@1, RevisionManifest        ║
  ║  • connections OAuthAppRegistry, My Connections, CredentialBroker      ║
  ║  • budgets     Micro-USD BudgetLedger (orthogonal to WorkBudget)       ║
  ║  • admissions  AdmitExecution, AdmissionRecord, Subscriptions          ║
  ║  • policy      AdmissionPolicy, PolicyPresets, mediation containment   ║
  ║  • executions  Observation cursors, AttemptToken, AttemptGateway       ║
  ║  • services    Artifacts, Reviews, Verification, Sessions, Identity    ║
  ╚════════╤═══════════════════════════╤══════════════════════════╤════════╝
           │ RE-09 / RE-10 Ports       │ AttemptGateway (HTTPS)   │ Storage
           ▼                           ▼                          ▼
  ┌─────────────────────┐   ┌─────────────────────┐    ┌──────────────────┐
  │     RUN ENGINE      │   │ ZERO-VAULT RECEIVER │    │ Mongo / Redis /  │
  │ • Durable replay    │   │ • K8s / OpenShell / │    │ Artifact Store   │
  │ • Dispatch & retry  │   │   Process / Thread  │    │ (Control Plane   │
  │ • Environment life  │   │ • ZERO vault keys   │    │  owned ONLY)     │
  └─────────────────────┘   └─────────────────────┘    └──────────────────┘
```

---

## 2. Canonical Public Model

The v4-Final platform replaces v3's overloaded `Element` taxonomy with **7 Core
Concepts** and **3 Platform Records** ([ADR-0001](adr/0001-v4-program-model-and-runtime.md)):

```text
  INTERFACES (pure)        CONNECTORS (typed)       ROLES (closed 3)
  ─────────────────        ──────────────────       ────────────────
  @port / @host_port  ──▶  Ref[Port]           ──▶  Resource   (@resource_type)
  (in-process Python)      (1-Port UUID)            • Saved config + .probe()

  @contract           ──▶  Slot[Contract]      ──▶  Operation  (@operation_type)
  (JSON I/O + Stream)      ProgramSlot[C]           • 1 bounded worker attempt
                                               ──▶  Program    (@coordinator_type)
                                                    • Durable workflow (graph@1
                                                      or installed Python)

  PLATFORM RECORDS (3)
  ────────────────────
  1. RevisionManifest  ──▶ 100% non-secret immutable lockfile at Publish time
  2. AdmissionRecord   ──▶ Frozen grants (ADR-0002) + budget/deadline (ADR-0003)
  3. Subscription      ──▶ Cron / Webhook / Stream + run_as -> AdmitExecution
```

- **Strict Role Invariants (`K-02`):**
  - Operations use `Ref[Port]` + `@host_port`, NEVER `Slot[Contract]`.
  - Programs compose via `Slot[Contract]` / `ProgramSlot[Contract]`, NEVER hold
    live `Ref[Port]`.
  - Visual graphs (`lumora.graph@1`) and installed Python coordinators share the
    exact same `ProgramRuntime`, `RevisionManifest`, admission, and observation
    pipeline (`K-05`).

---

## 3. MIT Axiomatic Design Matrix (`FR1..FR9 x DP1..DP9`)

Lumora follows **MIT Axiomatic Design (Independence Axiom)**: the architecture
MUST remain **strictly lower-triangular (decoupled)** — zero entries above the
main diagonal, zero upward imports (`DP_i` may NEVER import `DP_j` where `j > i`),
and zero circular coupling.

```text
  MIT AXIOMATIC DESIGN MATRIX (FR1..FR9 x DP1..DP9 — Strictly Lower-Triangular)
  ─────────────────────────────────────────────────────────────────────────────
  FR \ DP                             │ 1  2  3  4  5  6  7  8  9 │ Package(s)
  ────────────────────────────────────┼───────────────────────────┼────────────────────
  FR1  In-process & host ports        │ X  .  .  .  .  .  .  .  . │ lumora.sdk (@port)
  FR2  Wire contracts & catalog       │ .  X  .  .  .  .  .  .  . │ lumora.sdk, catalog
  FR3  Resources, DI stack & .probe() │ X  X  X  .  .  .  .  .  . │ lumora.resources
  FR4  Operations, effects & mediate  │ X  X  X  X  .  .  .  .  . │ lumora.operations
  FR5  ProgramRuntime & graph@1       │ .  X  .  X  X  .  .  .  . │ lumora.programs
  FR6  Immutable lockfiles & drift    │ X  X  X  X  X  X  .  .  . │ programs.revisions
  FR7  Admission, OAuth & micro-USD   │ .  X  X  X  X  X  X  .  . │ admissions/conn/bud
  FR8  Cron/webhook/stream triggers   │ .  X  .  .  .  X  X  X  . │ admissions.subs
  FR9  Trust, policy & zero-vault     │ X  X  X  X  X  X  X  X  X │ policy, gateway
  ────────────────────────────────────┴───────────────────────────┴────────────────────
  X = allowed dependency (j <= i)   . = FORBIDDEN (zero entries above main diagonal)
  DP1 || DP2 and DP7a (connections) || DP7b (budgets) are uncoupled peers.
```

**Evolution Invariant (Every Step & Every Future Addition):**
- Every migration milestone (`M1 -> M8`) and any future feature, module, or
  extension MUST preserve this lower-triangular matrix.
- Adding a new capability or `FR`/`DP` MUST either stay **uncoupled** (an
  independent peer or plugin depending only on `lumora.sdk`) or attach cleanly
  **below the diagonal** with zero upward back-edges into lower-ranked layers.
- Mechanically enforced on every test run by
  `test_v4_packages_obey_lower_triangular_dsm` in
  [platform/tests/architecture/test_v4_invariants.py](../../platform/tests/architecture/test_v4_invariants.py).

---

## 4. Hexagonal Package Layout (`platform/src/lumora/`)

```text
  platform/src/lumora/
  ├── sdk/               Pure declarations (DP1-DP5); ZERO lumora.* imports
  ├── catalog/           Plugin loader, registries, ShapeRule engine
  ├── resources/         Saved configs, AsyncExitStack DAG builder, .probe()
  ├── operations/        Invoker, Effects/Mediation, host/ (process, workspace)
  ├── programs/          graph/ (lumora.graph@1), composition/, revisions/
  ├── connections/       OAuthAppRegistry, My Connections, CredentialBroker
  ├── budgets/           Exact integer micro-USD BudgetLedger & deadlines
  ├── admissions/        AdmitExecution, AdmissionRecord, subscriptions/
  ├── policy/            AdmissionPolicy, PolicyPresets, trust-tier checks
  ├── executions/        Records, cursors, gateway/ (AttemptToken + Gateway),
  │                      adapters/run_engine/ (NO runengine.programs.graph!)
  ├── services/          artifacts/, reviews/, verification/, sessions/,
  │                      sharing/, identity/, reporting/, tracing/, administration/
  ├── infrastructure/
  │   └── clients/       Shared Mongo/Redis/HTTP transport clients (renamed M0)
  ├── api/               Thin FastAPI routers + /internal/attempt-gateway/*
  └── bootstrap/         Composition roots: platform.py, worker.py, receiver.py
```

**Dependency Direction Rule (`K-12`):**
- Capability plugins import **ONLY** from `lumora.sdk` (and `lumora.sdk.testing`
  in tests).
- Explicitly allowlisted first-party bridge plugins (`human_review`,
  `verification`, `artifacts`, `adlc`) may additionally import narrow domain/port
  contracts from `lumora.services.{reviews,verification,artifacts}.contracts`.
- Adapters import inward; domain and application layers never import FastAPI,
  MongoDB, Redis, Run Engine SDK, Temporal, or provider SDKs.

---

## 5. End-to-End Execution & Zero-Vault Flow

```text
  User / Trigger      Control Plane (CP)        Run Engine          Receiver
  ──────────────      ──────────────────        ──────────          ────────
        │                     │                     │                  │
        │ Run Program@rev     │                     │                  │
        ├────────────────────▶│ 1. AdmitExecution   │                  │
        │                     │    • Policy check   │                  │
        │                     │    • Pin OAuth gv   │                  │
        │                     │    • Reserve budget │                  │
        │                     │ 2. Start workflow   │                  │
        │                     ├────────────────────▶│ 3. Replay        │
        │                     │                     │    ProgramRuntime│
        │                     │ 4. Mint AttemptToken│                  │
        │                     │    (exp <= deadline)│                  │
        │                     │◀────────────────────┤ 5. Dispatch with │
        │                     │    RE-09 envelope   │    RE-10 limits  │
        │                     │                     ├─────────────────▶│
        │                     │                     │  6. DI build     │
        │                     │◀══ AttemptGateway ══╪══════════════════┤
        │                     │    (secrets, OAuth, │  7. Run Op +     │
        │                     │     streams, top-up)│     LIFO close   │
        │                     │                     │◀─── result/phase─┤
        │                     │ 8. Settle Budget    │                  │
        │ ◀── Live UI + Result│◀────────────────────┤                  │
        ▼                     ▼                     ▼                  ▼
```

---

## 6. Unified UI and Live Execution Experience

### Root Overview and Nested Execution Navigation

- **4-Tab Library (`K-12`):** `Programs | Operations | Resources | My Connections`,
  paired with `Executions` Workbench, `Reviews` Inbox, and `Triggers` view.
- **100% Schema-Driven Pickers:**
  - `Ref[P]` fields query `GET /api/resources?provides=<P>`.
  - `Slot[C]` / `CallStep` targets query `GET /api/callables?contract=<C>`.
  - `ProgramSlot[C]` targets query `GET /api/callables?contract=<C>&kind=program`.
- **Visual Canvas & Observation:** `lumora.graph@1` authors `CallStep` + local
  `MatchRoute`/`RuleRoute` edges. Live execution views render root-to-child
  drill-down, `step.uid#visit` occurrence selectors, resumable stream overlays,
  mediated HITL tool/review approvals, `ExecutionBudget` meters, and
  `RevisionManifest` drift badges with 1-click republish.

---

## 7. Current `main` vs. v4-Final Target (`M0 -> M8`)

| Area | Current `main` (v3 Baseline) | v4-Final Target (Frozen ADRs) | Cutover |
| --- | --- | --- | --- |
| **Plugin SDK & Catalog** | `lumora.elements`, `BaseElementSpec`, `ElementRegistry`, `ChildContracts` | `lumora.sdk` (`@port`, `@contract`, `ShapeRule`), `lumora.catalog` | `M1` |
| **Resources & Tools** | `ResourceCategory`, `$ref:` strings, `SingleTool`/`McpProxyTool` | UUID `Ref[P]`, `AsyncExitStack` DI, `.probe()`, `ToolSource` + `ToolSelection` | `M2` |
| **Operations & Retries** | Unconditional worker retries; `tools` vs `providers` split | Fail-closed `Effects.UNSAFE` / `Mediation.NONE` + **RE-10** `DispatchPhase` | `M3` |
| **Programs & Graphs** | Dual path: `ProgramCompiler` (`runengine.programs.graph`) + `CustomCoordinatorStrategy` | Unified `ProgramRuntime` + `lumora.graph@1` + `RevisionManifest` (**Big Delete Gate**) | `M4` |
| **Auth & Budgets** | `services/auth` `AuthHandle`, `WorkBudget` only | `AdmitExecution`, `My Connections` OAuth Broker, micro-USD `BudgetLedger` | `M5` |
| **Isolation & Ingress** | Receiver Mongo/Redis/vault env vars; split schedule/event admission | Zero-Vault Receiver + **RE-09** `attempt_envelope` + `AttemptGateway` + `Subscription` | `M6` |
| **Product UI** | `ElementContracts`, `ConditionalRouteEditor`, legacy pickers | 4-tab Library, schema-driven pickers, live overlays, budget meters | `M7` |
| **Remote & Release** | v13 images & partial remote coverage | Matched Zero-Vault K8s/OpenShell images, full matrix, ratchet `== 0` | `M8` |

---

## 8. Architecture Acceptance Checklist

Migration is complete **only** when every clause below is verified on current source:

1. **Frozen ADR Compliance:** Every clause in `ADR-0001` (`K-01..K-12`),
   `ADR-0002` (`S-01..S-06`), and `ADR-0003` (`B-01..B-05`) passes automated
   verification and is audited in `docs/evidence/`.
2. **Zero Ratchet Debt:** The `(location, symbol)` forbidden-pattern ratchet in
   `platform/tests/architecture/test_v4_invariants.py` reaches **zero**.
3. **Zero Graph-Engine Coupling:** Zero imports of `runengine.programs.graph` or
   `lumora.elements` remain anywhere in `platform/`.
4. **Zero-Vault Proof:** Canary secret is absent from Temporal history, logs,
   K8s pod specs, outputs, and error payloads across Local/Temporal x
   Thread/Process/K8s/OpenShell matrices.
5. **1:1 UI & ADLC End-to-End:** Browser E2E proves OAuth connect -> Resource
   `.probe()` -> Graph & Python Program publish/run -> resumable live overlay ->
   exact-subject Human Review -> budget & artifact inspection -> drift & republish.
