# Run Engine Integration Contracts (`v4-Final`)

Lumora owns application behavior, typed contracts, credential brokerage, budgets, and
policy. Run Engine owns scheduling, durable coordination, invocation dispatch, and
physical environment lifecycles.

The [sandbox capability diagnostics request](run-engine-sandbox-capability-diagnostics-request.md)
records an opaque relay failure hiding a missing host Landlock capability on non-Linux
hosts (such as macOS Docker Desktop). Strict refusal is correct; a Landlock-capable Linux
host remains necessary for `hard_requirement` Landlock enforcement.

## Verified Committed Baseline

Verified through M8 unification (2026-12-08): the companion Run Engine checkout is clean at commit
`35d00a4a9b875a4cd63cc362eec9567035bad268`
(`feat(runtime): add attempt activity IDs and worker-side profile resolution`),
building on `f9dbca150c3dab3e4054ca56a6c242e7dbbf0f99`,
`60393440efd3876cd6c81e0b013e8bf6d9167659`, and `da10d1ac32e93a9752b9b5db1e0c71eced2f4b16`.
It provides all integration seams (`RE-01..RE-11`, including `RE-09b`) consumed by Lumora v4-Final.
Use this committed baseline directly; package version `0.2.0` alone does not distinguish source
revisions.

Lumora v4-Final consumes Run Engine's coordination, invocation, managed environment, and
worker-side profile seams (`RE-09`, `RE-09b`, `RE-10`, and `RE-11`) without importing
`runengine.programs.graph`. See
[v4-Final development guide](../docs/program-platform-development.md).

| ID | Contract | Status on Verified Baseline (`35d00a4`) |
| --- | --- | --- |
| RE-01 | Portable arguments for registered program invocations | Verified. Application binding interpretation stays in Lumora. |
| RE-02 | Public observation of accepted direct children | Verified. Native retention/history defines observation limits. |
| RE-03 | Authenticated OpenShell mTLS for invocation and managed environments | Verified live in M8. Private certificates remain on dispatcher. |
| RE-04 | Exact native execution generation identity | Verified. Namespace/workflow/run identity distinguishes generations. |
| RE-05 | Typed OpenShell filesystem/process/Landlock/network policy | Verified live in M8 (`host.openshell.internal` Control Plane allowlist). |
| RE-06 | Conditional path convergence | Retained in Run Engine; Lumora runs `lumora.graph@1` directly on `ProgramRuntime`. |
| RE-07 | Explicit unknown-label failure | Retained in Run Engine; Lumora validates `MatchRoute`/`RuleRoute` directly. |
| RE-08 | Unresolved-join completion diagnostics | Retained in Run Engine; Lumora enforces `max_steps` bounded loops in `lumora.graph@1`. |
| **RE-09** | [Ephemeral out-of-band `attempt_envelope` delivery](run-engine-attempt-envelope-request.md) | **Verified live in M6 & M8.** Dispatcher-only `AttemptEnvelopeProvider` with `AttemptOrigin`; K8s suspended-Job -> `OwnerRef` 0400 Secret -> resume + GC; framed stdin prelude for Process/OpenShell/Pod exec. |
| **RE-09b** | Per-activity `AttemptOrigin.activity_id` + `env_id` step-lease fencing | **Verified live in M8.** Independent named-env steps run directly inside the owning workflow (zero throwaway child workflows), fenced by `(workflow_id, env_id, activity_id)` with versioned `record_minted_token` CAS and automatic lingering-lease B-04 settlement on cancel/teardown. |
| **RE-10** | [Per-invocation `max_attempts` & fail-closed `DispatchPhase`](run-engine-invocation-retry-descriptor-request.md) | **Verified live in M3–M8.** Per-invocation `max_attempts`, `start_to_close_timeout`, `schedule_to_start_timeout` propagated to Local & Temporal + 3-state `DispatchPhase = PRE_DISPATCH \| DISPATCHED \| UNKNOWN` (default `UNKNOWN`). |
| **RE-11** | Opaque `ProfileTarget` & worker-side `ProfileResolver` | **Verified live in M8.** Workflow payloads, child environments, and Temporal histories carry only opaque `ProfileTarget(name=...)`; `LumoraProfileResolver` resolves concrete `ExecutorConfig` strictly on the worker after verifying owner authorization against `AttemptOrigin`. Zero `ExecutorConfig` fields enter Temporal history. |

### v4-Final Lumora <-> Run Engine Seam Boundary

```text
  ┌────────────────────────────────────────────────────────────────────────┐
  │                        LUMORA CONTROL PLANE                            │
  │  Owns: lumora.graph@1, RevisionManifest, CredentialBroker,             │
  │        BudgetLedger, AdmissionPolicy, AttemptGateway                   │
  └──────────────────────────┬─────────────────────────────────────────────┘
                             │ Generic Outbound Seams ONLY (NO graph SDK!)
             ┌───────────────┼───────────────────┐
             ▼               ▼                   ▼
     RE-10 (M3..M8)   RE-09 / RE-09b      RE-11 (M8)
     max_attempts +   attempt_envelope +  ProfileTarget ->
     DispatchPhase    activity_id/env_id  worker ProfileResolver
             │               │                   │
             └───────────────┼───────────────────┘
                             ▼
  ╔════════════════════════════════════════════════════════════════════════╗
  ║                             RUN ENGINE                                 ║
  ║  • Durable Temporal replay & child coordination                        ║
  ║  • Invocation dispatch, cancellation, recovery                         ║
  ║  • Physical environment lifecycles (Thread/Process/K8s/OpenShell)      ║
  ╚════════════════════════════════════════════════════════════════════════╝
```

## Retained Reference Notes

- [Pool invocation cancellation](run-engine-invocation-cancellation-request.md): cooperative
  thread/process drain notes; Lumora retains retirement intent until bounded termination.
- [Conditional-routing request](run-engine-conditional-routing-request.md): preserved
  regression requirements; Lumora runs `lumora.graph@1` directly on `ProgramRuntime` with
  zero `runengine.programs.graph` imports.
- [Scoped file transfer proposal](run-engine-environment-file-io-request.md): exploratory
  out-of-band file I/O notes (not an implemented SDK capability); Lumora retains artifact
  storage and policy via Control Plane `AttemptGateway` + `artifact@1` workflow credentials.
- Historical pre-cutover patches live in [archive](archive/README.md) for reference only.
