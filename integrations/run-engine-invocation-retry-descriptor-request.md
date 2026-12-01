# Request RE-10: Per-Invocation `max_attempts` and Fail-Closed `FailureDescriptor.dispatch_phase`

- **Status:** Specified (target: Lumora **M3** — pending implementation in companion `run-engine`)
- **Inspected Run Engine Baseline:** `60393440efd3876cd6c81e0b013e8bf6d9167659`
- **Normative Authority:** [ADR-0001 (`K-10`)](../docs/architecture/adr/0001-v4-program-model-and-runtime.md) & [ADR-0003 (`B-04`, `B-05`)](../docs/architecture/adr/0003-hierarchical-execution-budgets.md)

---

## 1. Objective

Lumora v4-Final defaults every `@operation_type` fail-closed to
`Effects.UNSAFE` (e.g., creating a PR, charging an external API, mutating a
remote system). Blind transport-level retries (such as a global Temporal
activity retry default of `delivery_max_attempts=3`) cause duplicate side
effects and make safe budget hold settlement impossible.

Run Engine needs two small, generic invocation-delivery capabilities — keeping
all side-effect semantics and retry policies inside Lumora:

1. **Per-invocation `max_attempts`:** Override the global activity retry count
   per dispatch (specifically supporting `max_attempts=1` propagated directly
   into Temporal `RetryPolicy(maximum_attempts=1)`).
2. **Fail-closed `FailureDescriptor.dispatch_phase`:** A 3-state enum
   distinguishing guaranteed pre-dispatch failures from ambiguous or
   post-dispatch failures.

---

## 2. Fail-Closed `DispatchPhase` State Machine

```text
  Activity / Invocation Scheduled by Run Engine
        │
        ├──▶ Never dequeued by any worker
        │    (e.g. Temporal SCHEDULE_TO_START timeout,
        │     pre-start validation / placement refusal)
        │           │
        │           ▼
        │    ┌──────────────────────────────────────────────────────────┐
        │    │  dispatch_phase = DispatchPhase.PRE_DISPATCH             │
        │    │  • Affirmative proof receiver NEVER started execution    │
        │    │  • Lumora MAY auto-retry (minting a fresh AttemptToken)  │
        │    │  • BudgetLedger safely auto-releases hold to 0 uUSD      │
        │    └──────────────────────────────────────────────────────────┘
        │
        ├──▶ Receiver acknowledged start & returned failure
        │    (application error, non-zero exit after launch)
        │           │
        │           ▼
        │    ┌──────────────────────────────────────────────────────────┐
        │    │  dispatch_phase = DispatchPhase.DISPATCHED               │
        │    │  • Receiver executed (side effects may have occurred)    │
        │    │  • Effects.UNSAFE: NEVER auto-retry -> OUTCOME_UNKNOWN   │
        │    │  • BudgetLedger retains hold until settled/reconciled    │
        │    └──────────────────────────────────────────────────────────┘
        │
        └──▶ Ambiguous failure (DEFAULT — fail-closed!)
             (Temporal HEARTBEAT timeout, START_TO_CLOSE timeout,
              worker crash/loss, network partition, unknown error)
                    │
                    ▼
             ┌──────────────────────────────────────────────────────────┐
             │  dispatch_phase = DispatchPhase.UNKNOWN  (DEFAULT)       │
             │  • Cannot prove whether receiver executed                │
             │  • Treated identically to DISPATCHED for unsafe ops      │
             │  • Effects.UNSAFE -> FailureKind.OUTCOME_UNKNOWN         │
             │  • Effects.RECONCILABLE -> Lumora calls @op.reconcile    │
             │  • BudgetLedger retains conservative hold (no TTL drop)  │
             └──────────────────────────────────────────────────────────┘
```

---

## 3. Contract Details

### 3.1 Per-Invocation `max_attempts` & Deadline Clamping
- `InvocationRequest` / dispatch options accept optional `max_attempts: int | None`
  (`>= 1`) and `start_to_close_timeout` clamped by the caller to `<= deadline`.
- When `max_attempts` is provided, Run Engine MUST pass it verbatim to Temporal
  `RetryPolicy(maximum_attempts=max_attempts)` (and local executor loops),
  overriding any worker-wide default such as `delivery_max_attempts=3`.
- When `max_attempts=1`, Temporal MUST execute at most one activity attempt and
  surface the resulting `FailureDescriptor` immediately to the coordinator.

### 3.2 `FailureDescriptor.dispatch_phase` Mapping
- Enum values: `PRE_DISPATCH`, `DISPATCHED`, `UNKNOWN`.
- Default value on construction / deserialization: **`UNKNOWN`** (fail-closed).
- Authoritative Temporal `ActivityError` mapping:
  - `TimeoutType.SCHEDULE_TO_START` -> `PRE_DISPATCH` (verified: Temporal
    guarantees no worker polled the activity task).
  - Pre-launch admission/placement rejection before process/pod/sandbox creation
    -> `PRE_DISPATCH`.
  - Receiver-reported execution error -> `DISPATCHED`.
  - `TimeoutType.HEARTBEAT`, `TimeoutType.START_TO_CLOSE`,
    `TimeoutType.SCHEDULE_TO_CLOSE`, worker crash, cancellation race, or any
    unclassified error -> `UNKNOWN`.

---

## 4. Acceptance Criteria

1. Local and Temporal integration tests verify `max_attempts=1` executes a
   failing/timing-out invocation **exactly once** (never 3 times).
2. Simulated `SCHEDULE_TO_START` timeout (no polling worker) reports
   `dispatch_phase == PRE_DISPATCH`.
3. Simulated `START_TO_CLOSE` timeout, `HEARTBEAT` timeout, and mid-flight
   worker kill report `dispatch_phase == UNKNOWN` (never `PRE_DISPATCH`).
4. Explicit receiver application exception reports `dispatch_phase == DISPATCHED`.
5. Replay determinism: `FailureDescriptor.dispatch_phase` serializes cleanly
   through Temporal workflow history without breaking replay.
