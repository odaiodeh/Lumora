# Lumora

**From intent to reality.**

Lumora combines **lumen** (light) and **aurora** (dawn): intelligence bringing
ideas into verified reality, from initial intent to delivered outcome.

Lumora is a composable, zero-vault platform for authoring and executing agentic
development workflows. Typed **Resources** provide in-process dependencies,
bounded **Operations** perform recorded work, and durable **Programs** (visual
`lumora.graph@1` or installed Python coordinators) orchestrate both through one
shared runtime, policy, and observation model.

> **Architecture Constitution:** Lumora **v4-Final** (`M0 -> M8`) is complete on
> `main` (`v4_ratchet_baseline.json == {}`, `LEGACY_DSM_ALLOWLIST == 0`). Start
> with [docs/architecture/adr/README.md](docs/architecture/adr/README.md),
> [docs/status.md](docs/status.md), and [docs/plan.md](docs/plan.md).

## Canonical Public Model (v4-Final)

- **Port (`@port`, `@host_port`):** Pure in-process Python `Protocol` for
  Resource and host dependencies.
- **Contract (`@contract`):** Pure JSON wire interface `Contract[I, O, E]` with
  optional typed live stream events (`DELTA | LATEST | DURABLE`).
- **Resource (`@resource_type`):** Saved configuration providing `>= 1` Ports,
  constructed per attempt in one `AsyncExitStack`, supporting live `.probe()`.
- **Operation (`@operation_type`):** Single bounded, recorded worker call
  implementing `>= 1` Contracts via `Ref[Port]` + host ports (fail-closed
  `Effects.UNSAFE`, `Mediation.NONE`).
- **Program (`@coordinator_type`):** Durable workflow (`lumora.graph@1` or
  installed Python) implementing 1 Contract, declaring named owned/imported
  environments, and composing via `Slot[Contract]` / `ProgramSlot[Contract]` on
  a unified `ProgramRuntime`.
- **Platform Records:** Immutable `RevisionManifest` lockfiles, `AdmissionRecord`
  (pinned OAuth grants + micro-USD `ExecutionBudget`), and `Subscription`
  triggers (`cron`, `webhook`, `stream`).

## Architecture Overview

```text
  ┌──────────────────────────────────────────────────────────────────────┐
  │                       LUMORA 1:1 PRODUCT UI                          │
  │  Library: Programs │ Operations │ Resources │ My Connections         │
  │  Runtime: Studio (Design/JSON/Live Run) │ Action Inbox │ Triggers    │
  └──────────────────────────────────┬───────────────────────────────────┘
                                     │ HTTP / SSE
                                     ▼
  ╔══════════════════════════════════════════════════════════════════════╗
  ║                   LUMORA CONTROL PLANE (Hexagonal)                   ║
  ║                                                                      ║
  ║  • sdk / catalog     Pure declarations & declarative ShapeRule engine║
  ║  • resources / ops   UUID Ref[P], AsyncExitStack DI, Effects/Mediate ║
  ║  • programs          Unified ProgramRuntime, lumora.graph@1, Lockfile║
  ║  • connections       My Connections, OAuth 2.0 3LO CredentialBroker  ║
  ║  • budgets / policy  Micro-USD BudgetLedger, AdmissionPolicy, Tiers  ║
  ║  • gateway / domain  AttemptGateway, Artifacts, Reviews, Verification║
  ╚═════════════════╤═════════════════════════════════╤══════════════════╝
                    │ RE-09 / RE-10 Ports             │ AttemptGateway
                    ▼                                 ▼
  ┌──────────────────────────────────┐  ┌────────────────────────────────┐
  │           RUN ENGINE             │  │     ZERO-VAULT RECEIVERS       │
  │  • Temporal durable replay       │  │  • Thread / Process / K8s /    │
  │  • Invocation dispatch & retries │  │    OpenShell (ZERO vault keys) │
  │  • Physical environment lifecycle│  │  • Scoped AttemptToken only    │
  └──────────────────────────────────┘  └────────────────────────────────┘
```

Lumora owns product policy, typed contracts, credential brokerage, budgets, and
authoritative business records. Run Engine owns scheduling, durable coordination,
invocation dispatch, and physical environment lifecycles.

## Repository

| Directory | Responsibility |
| --- | --- |
| `platform/` | Hexagonal core (`lumora`), pure plugin SDK (`lumora.sdk`), capability plugins (`plugins`), API, workers, tests |
| `ui/` | 6-layer DSM React Flow Developer Cockpit Studio, 4-tab Library, Action Inbox, Triggers, shared API clients |
| `identity/` | Authentication, users, teams, and directory integration |
| `packages/service-support/` | Shared infrastructure utilities (`global_utils`) |
| `infra/` | Deployment charts (dedicated test infra lives in `platform/tests/infra/`) |
| `integrations/` | Companion Run Engine seam specifications (`RE-01..RE-10`) |
| `tools/dev/`, `tools/ci/` | Local service tooling and CI pipelines |

## Start and Develop

- [Frozen ADRs (`ADR-0001..0003`)](docs/architecture/adr/README.md)
- [Architecture overview](docs/architecture/README.md)
- [Current status](docs/status.md) and [release plan (`M0 -> M8`)](docs/plan.md)
- [v4-Final development & operations guide](docs/program-platform-development.md)
- [Platform setup](platform/README.md) and [UI setup](ui/README.md)
- [Run Engine integration seams](integrations/README.md)
- [Verification evidence index](docs/evidence/README.md)
- [Platform tests](platform/tests/README.md) and [local dev guide](tools/dev/LOCAL_DEV_GUIDE.md)
