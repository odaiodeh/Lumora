# ADR-0001: v4-Final Program Model, Unified Runtime, 1:1 UI, and Run Engine Seams

- **Status:** Accepted (Frozen — Co-Frozen with ADR-0002 & ADR-0003)
- **Date:** 2026-12-01
- **Supersedes:** [docs/architecture/coordinator-programs/README.md](../coordinator-programs/README.md) (Program v13 / native graph lowering)
- **Clauses:** `K-01` .. `K-12`
- **Dependencies:** None (root of the strictly acyclic `0001 <- 0002 <- 0003` DAG)

---

## 1. Context & Problem

Lumora's v3 architecture evolved two parallel worlds:
1. A generic `lumora.elements` layer (`BaseElementSpec`, `ElementRegistry`,
   `ResourceCategory`, `$ref:` strings, `ChildContracts`) mixing in-process
   dependencies, typed Operations, and graph-state nodes.
2. Dual execution paths inside `programs/` and `executions/` — a native graph
   lowering compiler (`ProgramCompiler`, `NativeGraphStrategy`, `PreparedGraph`,
   `runengine.programs.graph.*`, `_graph_sites`) alongside a separate
   `CustomCoordinatorStrategy` for installed Python coordinators.

This caused structural duplication, leaky control-plane plugin execution,
incompatible state models (`ProgramState.output` vs channels), and a UI that
could not reflect one coherent mental model.

---

## 2. Architecture Visuals

### 2.1 The 7 Core Concepts & Two-Connector Boundary

```text
  PURE INTERFACES (lumora.sdk — zero lumora.* or engine SDK imports)
  ──────────────────────────────────────────────────────────────────
    @port / @host_port                      @contract
    (in-process Python Protocol)            (JSON wire I / O / Stream E)
           │                                       │
           │ Ref[Port]                             │ Slot[Contract]
           │ (pure Resource UUID,                  │ ProgramSlot[Contract]
           │  1-Port monomorphic)                  │ (durable call connector)
           ▼                                       ▼
  ╔════════════════════════════════════════════════════════════════════════╗
  ║                     CLOSED 3 EXECUTION ROLES                           ║
  ║                                                                        ║
  ║  ┌──────────────────┐   Ref[P]   ┌──────────────────┐   Slot[C]        ║
  ║  │    RESOURCE      │◀───────────│    OPERATION     │◀───────────┐     ║
  ║  │ @resource_type   │            │ @operation_type  │            │     ║
  ║  │                  │            │                  │            │     ║
  ║  │ • Saved config   │            │ • Bounded worker │            │     ║
  ║  │ • Provides >=1   │            │   call (1 attempt│            │     ║
  ║  │   @port          │            │   = 1 execution) │            │     ║
  ║  │ • Live .probe()  │            │ • Implements >=1 │            │     ║
  ║  │ • Built per      │            │   @contract      │            │     ║
  ║  │   attempt in DI  │            │ • NEVER calls    │            │     ║
  ║  │                  │            │   Slot[C]        │            │     ║
  ║  └──────────────────┘            └──────────────────┘            │     ║
  ║                                                                  │     ║
  ║                                  ┌───────────────────────────────┴──┐  ║
  ║                                  │             PROGRAM              │  ║
  ║                                  │        @coordinator_type         │  ║
  ║                                  │                                  │  ║
  ║                                  │ • Durable workflow on            │  ║
  ║                                  │   ProgramRuntime (visual         │  ║
  ║                                  │   lumora.graph@1 OR Python)      │  ║
  ║                                  │ • Implements 1 @contract         │  ║
  ║                                  │ • Composes Ops & Programs via    │  ║
  ║                                  │   Slot[C] / ProgramSlot[C]       │  ║
  ║                                  │ • NEVER holds live Ref[Port]     │  ║
  ║                                  └──────────────────────────────────┘  ║
  ╚════════════════════════════════════════════════════════════════════════╝
```

### 2.2 Single-Attempt DI Lifecycle (`AsyncExitStack`)

```text
  Worker receives Attempt (Operation + frozen RevisionManifest + Ref[P] UUIDs)
        │
        ▼
  ┌────────────────────────────────────────────────────────────────────────┐
  │  1. Validate Ref[P] DAG (acyclic, monomorphic Port match)              │
  │  2. Resolve Scope:                                                     │
  │     • ATTEMPT_SHARED (default) ──▶ 1 instance per Resource UUID        │
  │     • EDGE_ISOLATED (opt-in)   ──▶ 1 fresh instance per incoming edge  │
  │  3. Construct bottom-up inside ONE AsyncExitStack                      │
  │     (Worker-lifetime credential-free HttpClientPool injected cleanly)  │
  └──────────────────────────┬─────────────────────────────────────────────┘
                             │
                             ▼
  ┌────────────────────────────────────────────────────────────────────────┐
  │  4. Execute Operation(input, deps, host_ports, ctx: OperationContext)  │
  └──────────────────────────┬─────────────────────────────────────────────┘
                             │ success, error, OR cancellation
                             ▼
  ┌────────────────────────────────────────────────────────────────────────┐
  │  5. Guaranteed LIFO AsyncExitStack.aclose()                            │
  │     (drains & closes every resource even on partial construction fail) │
  └────────────────────────────────────────────────────────────────────────┘
```

### 2.3 Unified `ProgramRuntime` & `lumora.graph@1`

```text
  Visual Graph Authoring                     Installed Python Coordinator
  (lumora.graph@1)                           (e.g. adlc, agents.loop@1)
          │                                              │
          └──────────────────────┬───────────────────────┘
                                 │ SAME publication, RevisionManifest,
                                 │ AdmissionRecord, & ProgramRuntime!
                                 ▼
  ╔════════════════════════════════════════════════════════════════════════╗
  ║                    ProgramRuntime (Deterministic)                      ║
  ║                                                                        ║
  ║  • Executes on Temporal replay (zero external GraphCheckpointStore)    ║
  ║  • lumora.graph@1 is a built-in @coordinator_type (~250 lines):        ║
  ║      - One step kind: CallStep (targets Slot[C] / ProgramSlot[C])      ║
  ║      - 3-scope state: input | results.<step> | values.<chan>           ║
  ║        (SINGLE | APPEND | MERGE_MAP; ProgramState.output deleted)      ║
  ║      - Local MatchRoute / RuleRoute (ZERO worker dispatches!)          ║
  ║      - JoinPolicy.ACTIVE + reducible loops only                        ║
  ║      - Parallel frontier writes committed in lexical step.uid order    ║
  ║      - Large values payloads spill via Artifact Claim-Check            ║
  ╚════════════════╤═══════════════════════════════════╤═══════════════════╝
                   │                                   │
          OperationBinding                      ProgramBinding
     (placement, retries, approval)     (pinned rev OR owned inline body,
                   │                     environment_imports, no auto-retry)
                   ▼                                   ▼
     ┌───────────────────────────┐       ┌───────────────────────────────┐
     │ Run Engine Invocation     │       │ Run Engine Child Coordination │
     │ (RE-09 envelope + RE-10)  │       │ (Durable Child Program Run)   │
     └───────────────────────────┘       └───────────────────────────────┘
```

### 2.4 Hexagonal Boundary: Lumora vs. Run Engine

```text
  ┌────────────────────────────────────────────────────────────────────────┐
  │                         LUMORA CONTROL PLANE                           │
  │  sdk │ catalog │ resources │ operations │ programs (incl. graph@1!)    │
  │  connections │ budgets │ admissions │ policy │ executions │ services   │
  │                                                                        │
  │  Owns: business contracts, RevisionManifest, AdmissionRecord,          │
  │        CredentialBroker, BudgetLedger, AttemptGateway, 1:1 UI          │
  └──────────────────────────┬─────────────────────────────────────────────┘
                             │ Narrow Outbound Ports (NO runengine.programs.graph!)
             ┌───────────────┴───────────────┐
             ▼                               ▼
     RE-10 Seam                       RE-09 Seam
     (max_attempts +                  (opaque per-attempt
      DispatchPhase)                   attempt_envelope)
             │                               │
             └───────────────┬───────────────┘
                             ▼
  ╔════════════════════════════════════════════════════════════════════════╗
  ║                              RUN ENGINE                                ║
  ║  • Durable coordination & Temporal replay                              ║
  ║  • Invocation dispatch, cancellation, recovery                         ║
  ║  • Physical environment lifecycles (Thread/Process/K8s/OpenShell)      ║
  ║  • ZERO Lumora graph semantics, ZERO vault keys, ZERO OAuth logic      ║
  ╚════════════════════════════════════════════════════════════════════════╝
```

### 2.5 1:1 Product UI & Schema-Driven Pickers

```text
  ┌────────────────────────────────────────────────────────────────────────┐
  │                       LUMORA 1:1 PRODUCT UI                            │
  ├──────────────────┬──────────────────┬─────────────────┬────────────────┤
  │  LIBRARY (4 Tabs)│  EXECUTIONS      │  REVIEWS        │  TRIGGERS      │
  │  1. Programs     │  • Resumable     │  • Durable HITL │  • Cron / Hook │
  │  2. Operations   │    live overlays │    inbox        │    / Stream    │
  │  3. Resources    │  • step#visit    │  • Exact-subject│  • Service     │
  │  4. My           │  • Budget meters │    previews     │    Principal   │
  │     Connections  │  • Child drill   │                 │    run_as      │
  └────────┬─────────┴──────────────────┴─────────────────┴────────────────┘
           │ 100% Schema-Driven Discovery (Zero Hardcoded Categories)
           ├──▶ Ref[P]          ──▶ GET /api/resources?provides=<P>
           ├──▶ Slot[C]         ──▶ GET /api/callables?contract=<C>
           └──▶ ProgramSlot[C]  ──▶ GET /api/callables?contract=<C>&kind=program
```

---

## 3. Normative Clauses (`K-01` .. `K-12`)

### `K-01` — Pure Open Interfaces (`@port`, `@host_port`, `@contract`)
- `@port` declares a `@runtime_checkable`, monomorphic Python `Protocol` for
  in-process Resource dependencies. It supports nominal subtyping via `extends=`
  and UI discovery grouping via open string `group=`.
- `@host_port(lifetime=ATTEMPT | WORKER)` declares runtime-provided host
  capabilities (e.g., `SubprocessRunner`, `WorkspaceFiles`, `HttpClientPool`)
  injected as keyword-only parameters.
- `@contract` declares a JSON wire interface `Contract[I, O, E]` with Pydantic
  input `I`, output `O`, and optional typed live stream events `E` carrying
  `StreamDelivery = DELTA | LATEST | DURABLE`. Contracts support nominal
  `refines=`, open string `family=`, and pure-data `ContractAdapter` transforms.
- **Invariant:** `@port`, `@host_port`, and `@contract` MUST carry **zero**
  security, trust, or policy flags. Policy belongs exclusively in `ADR-0002`.

### `K-02` — Closed 3 Execution Roles & Pure Connectors
- Lumora defines exactly three closed execution roles:
  1. **Resource** (`@resource_type`): saved configuration providing `>= 1`
     `@port`s.
  2. **Operation** (`@operation_type`): single bounded, recorded worker call
     implementing `>= 1` `@contract`s using `Ref[P]` and `@host_port`s.
  3. **Program** (`@coordinator_type`): durable workflow implementing exactly 1
     `@contract` and composing callables via `Slot[C]` / `ProgramSlot[C]`.
- `Ref[P]` is a pure monomorphic Resource UUID bound to one `@port` `P`. Union
  refs (`Ref[A | B]`), `$ref:` strings, `ResourceCategory`, and `(category, rid)`
  keys are **forbidden**.
- **Strict Role Separation:** Operations CANNOT invoke `Slot[C]`; Programs
  CANNOT hold live `Ref[P]` instances.
- All tool integrations unify under `ToolSource` (`@port`) +
  `ToolSelection(source=Ref[ToolSource], pinned_tools=...)`, eliminating the
  legacy `SingleTool`/`McpProxyTool` and `tools`-vs-`providers` split.

### `K-03` — Single-Attempt DI Lifecycle & `.probe()`
- Every Operation attempt builds its transitive `Ref[P]` DAG bottom-up and tears
  it down in guaranteed LIFO order inside one `AsyncExitStack` (including on
  partial construction failure or cancellation).
- Default sharing scope is `Scope.ATTEMPT_SHARED` (deduplicated by Resource
  UUID); `Scope.EDGE_ISOLATED` is opt-in per incoming edge for stateful
  resources requiring independent instances.
- Credential-free worker-lifetime `HttpClientPool` is supplied via `@host_port`.
- Resources may implement `.probe(cfg, deps)` for live "Test Connection"
  verification without executing a full Program.

### `K-04` — Declarative `ShapeRule`s (Zero Control-Plane Plugin Code)
- Dynamic effective contract and host-port inference (e.g., an agent operation
  selecting output schema or workspace host port from configuration) MUST be
  expressed as pure declarative `ShapeRule` data evaluated by `lumora.catalog`.
- Control-plane Python callbacks (`ChildContracts`, `ConfiguredInterface`) are
  deleted. Both Tier-1 (`TRUSTED_CODE`) and Tier-2 (`UNTRUSTED_SANDBOX`) plugins
  use the exact same `ShapeRule` engine.

### `K-05` — Unified `ProgramRuntime` & Deterministic `lumora.graph@1`
- `lumora.graph@1` is a built-in deterministic `@coordinator_type` running on
  the exact same `ProgramRuntime` as installed Python coordinators.
- `lumora.graph@1` invariants:
  - Exactly one step kind: `CallStep`.
  - 3-scope state: `input`, `results.<step>`, and `values.<chan>` (channel
    reducers: `SINGLE | APPEND | MERGE_MAP`). `ProgramState.output` is deleted.
  - Routing uses pure coordinator-local `MatchRoute` / `RuleRoute` with **zero**
    worker dispatches for routing decisions.
  - Joins enforce `JoinPolicy.ACTIVE`.
  - Loops MUST be reducible; a back-edge asserts no active sibling remains in
    `Loop(h)` and clears `results[Loop(h)]` before re-entering header `h`.
  - Parallel frontier writes commit strictly in **lexical `step.uid` order** to
    guarantee replay determinism.
  - Every executed step occurrence carries a stable `step.uid#visit` key for
    resumable observation cursors and UI overlays.

### `K-06` — Graph Durability & Large Payload Guard
- `lumora.graph@1` relies on pure deterministic `ProgramRuntime` replay over
  Temporal; there is **no** external `GraphCheckpointStore` in v4.
- `values` channel payloads exceeding the frozen inline byte threshold MUST
  spill automatically through Artifact Claim-Check (`BlobArtifactRef`) so
  Temporal workflow history remains bounded.
- Maximum graph step/event ceilings are gated on measured Temporal history size
  and event count before introducing `ContinueAsNew`.

### `K-07` — `Slot[C]` / `ProgramSlot[C]` & `CallBinding`
- `Slot[C]` binds any Operation or Program implementing `@contract` `C` (with
  optional declarative `SlotRequires` constraints).
- `ProgramSlot[C]` restricts binding to Programs implementing `C` when the
  caller requires durable child handles or cancellation semantics.
- `CallBinding` is a discriminated union:
  - `OperationBinding`: placement profile, retry policy (bounded by `K-10`), and
    approval policy.
  - `ProgramBinding`: pinned `ProgramRef@rev` or owned inline body,
    `environment_imports`, and **no auto-retry**.

### `K-08` — 3 Platform Records & Acyclic Extension Hooks
- **`Revision` (`RevisionManifest`):** 100% non-secret immutable lockfile
  created at Publish time, pinning schema versions (`type@1`, decoupled from
  plugin release semver), resolved effective contracts, evaluated `ShapeRule`s,
  and transitive `Ref[P]` closure. Installed-schema or target drift surfaces a
  drift badge and requires explicit 1-click republish / revision adoption.
- **`AdmissionRecord`:** written once per Execution or trigger tick by
  `AdmitExecution`. Exposes abstract typed extension hooks `grants` (defined in
  [ADR-0002](0002-trust-connections-and-zero-vault.md)) and `budget` (defined in
  [ADR-0003](0003-hierarchical-execution-budgets.md)) so `ADR-0001` has zero
  back-edges.
- **`Subscription`:** connects an `EventSource` (cron, webhook, or stream) to a
  pinned `ProgramRef@rev` with explicit `run_as: ServicePrincipal` and
  deduplication/idempotency key, routing exclusively through `AdmitExecution`.

### `K-09` — Abstract `OperationContext`
- `OperationContext` exposes `call`, `events` (`DELTA | LATEST | DURABLE`),
  `approvals`, `secrets`, `budget`, `trace`, and `cancel` as pure inward ports.
- Local/in-process attempts bind them to local adapters; remote isolated
  placements bind them exclusively to `AttemptGateway` ([ADR-0002](0002-trust-connections-and-zero-vault.md)).

### `K-10` — Fail-Closed Effects, Mediation & Run Engine Seam `RE-10`
- Every `@operation_type` defaults fail-closed to `effects=Effects.UNSAFE` and
  `mediation=Mediation.NONE`.
  - `Effects`: `PURE | IDEMPOTENT | RECONCILABLE | UNSAFE`.
  - `Mediation`: `FULL | NONE`.
- Run Engine seam **RE-10** ([spec](../../../integrations/run-engine-invocation-retry-descriptor-request.md))
  adds:
  1. Per-invocation `max_attempts` propagated to Temporal (allowing
     `max_attempts=1` to override any global worker default such as `3`).
  2. 3-state fail-closed `FailureDescriptor.dispatch_phase = PRE_DISPATCH | DISPATCHED | UNKNOWN`
     (default `UNKNOWN`; Temporal `SCHEDULE_TO_START` maps to `PRE_DISPATCH`;
     `HEARTBEAT`, `START_TO_CLOSE`, and worker loss map to `UNKNOWN`).
- **Retry Safety Rule:** Only affirmative `PRE_DISPATCH` permits a new
  policy-authorized retry (minting a fresh `AttemptToken`). For `Effects.UNSAFE`,
  `DISPATCHED` and `UNKNOWN` NEVER auto-retry; they yield
  `FailureKind.OUTCOME_UNKNOWN` (or invoke `@op.reconcile` for
  `Effects.RECONCILABLE`).

### `K-11` — Generic Ephemeral Out-of-Band Envelope (`RE-09`)
- Run Engine seam **RE-09** ([spec](../../../integrations/run-engine-attempt-envelope-request.md))
  provides an opaque dispatcher-side hook delivering per-attempt private
  `attempt_envelope` bytes out of band — NEVER in `InvocationRequest`,
  `RUNENGINE_PARAMS`, argv, environment variables, logs, or Temporal history.
- Kubernetes Job transport uses a race-free sequence: create
  `V1Job(suspend=True)` -> create read-only `Secret(mode=0400)` with
  `OwnerReference(uid=job.metadata.uid, controller=True)` -> patch
  `V1Job(suspend=False)` (plus orphan reconciliation for abandoned suspended
  Jobs).
- Process, OpenShell, and retained-pod `exec` transports use a framed private
  stdin prelude.

### `K-12` — 1:1 UI Mental Model & Package Ownership
- The React UI reflects the v4 model 1:1: 4 Library tabs (`Programs | Operations | Resources | My Connections`) plus `Executions` Workbench, `Reviews` Inbox, and
  `Triggers` view.
- `platform/src/lumora/sdk/` owns all pure plugin-facing declarations with
  **zero** imports from the rest of `lumora.*` or external engine SDKs.
- Capability plugins import **ONLY** from `lumora.sdk` (and `lumora.sdk.testing`
  in tests). Explicitly allowlisted first-party platform-bridge plugins
  (`human_review`, `verification`, `artifacts`, `adlc`) may additionally import
  narrow domain/port contracts from `lumora.services.{reviews,verification,artifacts}.contracts`.

---

## 4. Consequences & Hard Deletions

- **Deleted at `M2`–`M4`:** `lumora.elements.*`, `BaseElementSpec`,
  `ElementRegistry`, `ElementBundle`, `ResourceCategory`, `CategoryBuilders`,
  `$ref:` strings, `SingleTool`/`McpProxyTool`, `ProgramCompiler` graph path,
  `NativeGraphStrategy`, `CustomCoordinatorStrategy`, `PreparedGraph`,
  `PreparedCoordinator`, `ProgramGraphState`, `AgentProgramGraphState`,
  `GraphElementSpec`, `ProgramState.output`, `programs/graph/*`, `_graph_sites`,
  `ChildContracts`, `ConfiguredInterface`, `runengine.programs.graph.*`, and
  `plugins/{actions,mas,routing,human_interaction}`.
- **Retained & Ported:** All proven product guarantees (C5/C6/C7, file/Git
  completion, exact-subject Human Review, independent verification, ADLC
  journeys, and `WorkBudget`) are ported to v4 conformance tests *before*
  deleting their v3 hosts.
