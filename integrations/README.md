# Run Engine integration handoffs

Lumora owns application behavior. Run Engine owns traversal, coordination,
invocation and environment lifecycle. This inventory tracks the integration
contracts without moving Lumora business logic into its execution infrastructure.

The [sandbox capability diagnostics request](run-engine-sandbox-capability-diagnostics-request.md)
records an opaque relay failure hiding a missing host Landlock capability. Strict
refusal is correct; a supported Linux host remains necessary. This is not an engine patch.

## Current dependency: committed SDK

Verified on 2026-12-05: the local Run Engine checkout is clean at commit
`f9dbca150c3dab3e4054ca56a6c242e7dbbf0f99`
(`feat(runtime): add dispatch-phase failure semantics and out-of-band attempt envelopes`),
building on `60393440efd3876cd6c81e0b013e8bf6d9167659` and `da10d1ac32e93a9752b9b5db1e0c71eced2f4b16`.
It includes all earlier integration extensions (`RE-01..RE-08`) plus both v4-Final
generic runtime seams: **RE-10** (per-invocation `max_attempts`, caller-clamped
timeouts, and fail-closed 3-state `FailureDescriptor.dispatch_phase`) and **RE-09**
(dispatcher-only `AttemptEnvelopeProvider` and out-of-band `attempt_envelope` delivery).
Use this committed baseline; do not apply historical patches to it. Package
version `0.2.0` alone does not distinguish this source from earlier checkouts.
This verification establishes a local commit, not a published release or push.

Lumora v4-Final uses Run Engine's coordination and invocation seams (`RE-09` and `RE-10`)
without importing `runengine.programs.graph`. See [development setup](../docs/program-platform-development.md).

| ID | Contract | Status on the committed baseline |
| --- | --- | --- |
| RE-01 | Portable arguments for registered program-node mappings | Included. Application binding interpretation remains in Lumora. |
| RE-02 | Public observation of accepted direct children | Included. Native retention/history still defines observation limits. |
| RE-03 | Authenticated OpenShell TLS for invocation and managed environments | Included. Private certificate/key contents remain on the dispatcher. |
| RE-04 | Exact native execution generation identity | Included. Namespace/workflow/run identity distinguishes rapid schedule starts. |
| RE-05 | Typed OpenShell filesystem/process/Landlock/network policy | Included. Current network subset is hosts/ports/executables; URL paths/methods are unsupported. |
| RE-06 | Conditional selected paths rejoin correctly | Implemented by committed ACTIVE joins, including pending frontier and loop/checkpoint handling. |
| RE-07 | Explicit unknown-label failure | Fixed by `6039344`: validate the entire selection before scheduling, fail with `UNKNOWN_CONDITION_LABEL`, and omit returned values from diagnostics/condition events. Legacy IGNORE remains supported. |
| RE-08 | Unresolved-join completion diagnostics | ACTIVE traversal now fails when retained dependencies cannot progress. Strict labels are supplied separately by RE-07; intentional termination need not execute the declared exit. |
| **RE-09** | [Ephemeral out-of-band `attempt_envelope` delivery](run-engine-attempt-envelope-request.md) | **Implemented in `f9dbca1` (consumed in M6).** Supersedes `run-engine-private-receiver-delivery-request.md`. Dispatcher-only `AttemptEnvelopeProvider` with `AttemptOrigin`; K8s suspended-Job -> OwnerRef 0400 Secret -> resume + orphan GC; framed stdin prelude for Process/OpenShell/Pod exec. |
| **RE-10** | [Per-invocation `max_attempts` & fail-closed `DispatchPhase`](run-engine-invocation-retry-descriptor-request.md) | **Implemented in `f9dbca1` (consumed in M3).** Per-invocation `max_attempts`, `start_to_close_timeout`, `schedule_to_start_timeout` propagated to Local and Temporal + 3-state `DispatchPhase = PRE_DISPATCH \| DISPATCHED \| UNKNOWN` (default `UNKNOWN`). |

### v4-Final Lumora <-> Run Engine Seam Boundary

```text
  ┌────────────────────────────────────────────────────────────────────────┐
  │                        LUMORA CONTROL PLANE                            │
  │  Owns: lumora.graph@1, RevisionManifest, CredentialBroker,             │
  │        BudgetLedger, AdmissionPolicy, AttemptGateway                   │
  └──────────────────────────┬─────────────────────────────────────────────┘
                             │ Generic Outbound Seams ONLY (NO graph SDK!)
             ┌───────────────┴───────────────┐
             ▼                               ▼
     RE-10 (M3)                       RE-09 (M6)
     max_attempts +                   opaque attempt_envelope
     DispatchPhase (3-state)          (K8s OwnerRef Secret / stdin prelude)
             │                               │
             └───────────────┬───────────────┘
                             ▼
  ╔════════════════════════════════════════════════════════════════════════╗
  ║                             RUN ENGINE                                 ║
  ║  • Durable Temporal replay & child coordination                        ║
  ║  • Invocation dispatch, cancellation, recovery                         ║
  ║  • Physical environment lifecycles (Thread/Process/K8s/OpenShell)      ║
  ╚════════════════════════════════════════════════════════════════════════╝
```

> **v4-Final Note (`ADR-0001`):** At **M4**, Lumora deletes all imports of
> `runengine.programs.graph.*` and runs `lumora.graph@1` directly on
> `ProgramRuntime`. Run Engine remains responsible for scheduling, durable
> coordination, invocation dispatch, physical environment lifecycles, and
> generic seams **RE-09** and **RE-10**.

## Earlier verification against the join commit

Independent Lumora-side checks on 2026-10-30:

- SDK active-join units and join integration modules: **135 passed**, no skips,
  in 30.40 seconds, including actual Temporal on Lumora's `127.0.0.1:7234`.
  One existing `MapReduceState.items` shadow warning was reported.
  JUnit: `/tmp/lumora-engine-joins-temporal-adoption-20261030.xml`.
  An earlier run passed 95 and skipped 40 without the Temporal enable flag;
  the enabled run supersedes that limited result.
- Lumora condition, blueprint and actual Temporal condition/replay modules:
  **45 passed** in 12.96 seconds. Temporal used Lumora's own `127.0.0.1:7234`
  service with separate workers and thread/process condition invocation.
  JUnit: `/tmp/lumora-engine-conditions-adoption-20261030.xml`.
- Full current nonremote Lumora gate with TypeScript API clients: **589 passed**,
  zero failures/errors/skips or reported warnings, 239.65 seconds. Remote program,
  OpenShell policy and paid coding modules were excluded for separate execution.
  JUnit: `/tmp/lumora-committed-engine-platform-20261030.xml`.
- The unchanged [SDK-only reproduction](repros/conditional_join.py) now produces:

```json
{"condition_outcome":"yes","phase":"completed","visits":["choose","yes","finish"],"declared_exit_executed":true}
{"condition_outcome":"typo","phase":"completed","visits":["choose"],"declared_exit_executed":false}
```

The SDK owner's `tests/VERIFICATION.md`, section “Conditional active-path joins:
2026-10-30”, records broader SDK regression, checkpoint, native replay, lint and
type checks. Those are owner-reported results, not a full SDK gate rerun by Lumora.
For that earlier join commit, Lumora rebuilt Kubernetes/OpenShell receiver images
and verified **1,173 Python files per image** against the then-current sources. Its deterministic remote matrix
passed **28 cases** across Local/Temporal and Kubernetes/OpenShell, including
composition, dependencies, environment lifetime/borrowing, private settings, replay
and physical cleanup. The OpenShell allow/deny policy matrix passed **8 cases**
across both hosts and environment lifetimes. No paid model tests ran. These results
do not cover remote worker loss, concurrent Codex, or Celery. Exact image identities
and reports are in the [archived execution evidence](../docs/evidence/archive/execution-platform-migration-2026-11-04.md#committed-run-engine-adoption-2026-10-30).

## Strict-label adoption (2026-10-30)

The unchanged SDK-only reproduction now raises a permanent contract failure for
`typo`, with code `UNKNOWN_CONDITION_LABEL` and only `{node_uid: choose}` in its
details. A valid `yes` still reaches `finish`. Independent SDK strict/legacy/checkpoint/replay and join checks passed **232 cases**
in 49.37 seconds on Lumora Temporal 7234 with thread/process receivers, no skips
and one existing fixture warning. JUnit:
`/tmp/lumora-engine-label-policy-adoption-20261030.xml`. The current nonremote Lumora gate passed **589 cases** in 301.45 seconds, with
zero failures/errors/skips or reported warnings:
`/tmp/lumora-strict-label-platform-20261030.xml`. Matched Kubernetes/OpenShell images each match **1,175 Python files**. The
Local/Temporal × Kubernetes/OpenShell program matrix passed **28 cases** in
358.81 seconds, no failures/errors/skips or reported warnings. JUnit:
`/tmp/lumora-strict-label-remote-20261030.xml`. Exact image identities are in the
archived execution evidence linked above. The policy matrix above belongs to the preceding join commit;
it was not rerun for this label-only SDK change. The earlier
results above belong to `da10d1ac`, not automatically to this newer SDK.

Lumora retains its application condition normalization and declared-label checks.
They define boolean and legacy `END` semantics before generic engine routing.
The engine remains independent of those product meanings.

New plans default to `UnknownLabelPolicy.ERROR`; missing policy in old recorded
plans/checkpoints retains IGNORE. Whole scalar/list/tuple selections are validated
before scheduling any successors. Empty lists/tuples select no route; empty strings
and `END` are ordinary exact declared labels. Mismatched checkpoint policy is
rejected. Old strict parsers reject new ERROR plans, so deploy matched coordinators
and receivers. Graphs constructed inside durable application programs need their
own upgrade/replay review. Safe errors/events do not remove ordinary return values
from native invocation histories: data/secret policies still apply.

## Upgrade and recovery boundary

The subsequent native-action module migration was also verified against this SDK
with fresh source-matched receiver images: **28 remote cases passed** across
Local/Temporal and Kubernetes/OpenShell. This confirms existing remote composition
and environment contracts after Lumora's module moves, not remote condition-label
invocation specifically. Current image identities, scope and the separate broad/
focused action gates are in the [archived action evidence](../docs/evidence/archive/execution-platform-migration-2026-11-04.md#native-async-action-migration-2026-10-30).

New `GraphBuilder` plans default to ACTIVE. Explicit ALL and recorded plans without
a policy retain ALL behavior. The policy belongs to the strict `GraphPlan` /
`GraphProgramInput` boundary, not topology. Older strict parsers reject ACTIVE
plans instead of silently interpreting them as ALL. See Run Engine's
`src/runengine/COMPATIBILITY.md` before deploying coordinators and receivers.

The unreleased Lumora-side prototype placed policy in a different payload layout.
Its requests/checkpoints are incompatible with the committed ACTIVE layout.
Rebuild unsubmitted prototype graphs; finish already submitted prototype executions
on their original compatible implementation. Keep old workers/recovery material
until actual drain is verified. This document does not assert those runs are drained.

Historical patches are preserved in [archive](archive/README.md) for investigation
and recovery, not installation into the current SDK.

## Remaining handoff

[Pool invocation cancellation](run-engine-invocation-cancellation-request.md) records
the inspected thread/process drain behavior, native observation and acceptance
criteria for prompt cooperative receiver cancellation. Lumora currently retains
retirement intent until the bounded invocation actually terminates.

[Conditional-routing request](run-engine-conditional-routing-request.md) retains
original reproductions and acceptance requirements. RE-06/RE-07 and the ACTIVE stalled-frontier part of RE-08 are now implemented.
Retain the original acceptance criteria as regression requirements and complete
matched deployment/upgrade validation. Do not reimplement traversal in Lumora.

Separate investigations remain richer supported OpenShell egress controls and
private-secret provisioning into engine-owned environments. Establish actual
backend capabilities before adding interfaces. Current live evidence for external
secret mounts/files does not prove automatic managed-environment secret setup.
Lumora continues to own authorization, approved profiles, provider credential
resolution, review schemas, agent behavior and application condition semantics.

## Environment file-I/O investigation

The [private receiver delivery request](run-engine-private-receiver-delivery-request.md)
describes the distinct trusted invocation identity and out-of-band setup capability
needed for automatic per-root workflow credentials on isolated receivers.

The [scoped file transfer proposal](run-engine-environment-file-io-request.md)
records the checked environment ports and a possible out-of-band contract for
strict credential isolation. It is not a confirmed bug or an implemented SDK
capability. Lumora retains artifact policy/storage and the SDK retains environment
identity, grants and lifetime. No companion source change was made.
