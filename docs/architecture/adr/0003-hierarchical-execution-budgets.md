# ADR-0003: Hierarchical Execution Budgets and Authoritative Deadlines

- **Status:** Accepted (Frozen — Co-Frozen with ADR-0001 & ADR-0002)
- **Date:** 2026-12-01
- **Clauses:** `B-01` .. `B-05`
- **Depends On:** [ADR-0001](0001-v4-program-model-and-runtime.md) (`K-08`, `K-10`), [ADR-0002](0002-trust-connections-and-zero-vault.md) (`S-05`)

---

## 1. Context & Problem

Lumora already enforces structural `WorkBudget` limits (`dispatches`,
`children`, `depth`), but autonomous multi-turn agents and parallel `map`
branches can still burn unbounded LLM spend, tokens, or wall-clock time unless
monetary and temporal caps are reserved atomically across the entire ancestor
chain and reconciled safely when an attempt's outcome is unknown.

---

## 2. Architecture Visuals

### 2.1 Orthogonal Budgets & Monotonic Ancestor Scope Chain

```text
  STRUCTURAL CAP (Retained)                RESOURCE / COST CAP (New — M5)
  ─────────────────────────                ──────────────────────────────
  WorkBudget                               ExecutionBudget (BudgetLedger)
  • max_dispatches                         • max_cost_microusd  (exact int!)
  • max_children                           • max_tokens         (exact int)
  • max_depth                              • max_wall_seconds   (──▶ deadline)

  MONOTONIC SCOPE CHAIN (Children May Only Narrow, Never Widen)
  ─────────────────────────────────────────────────────────────
  ┌────────────────────────────────────────────────────────────────────────┐
  │ root_scope     cap = 5_000_000 uUSD ($5.00)   deadline = T0 + 1800s    │
  └──────────────────────────┬─────────────────────────────────────────────┘
                             │ inherits [root_scope]
                             ▼
  ┌────────────────────────────────────────────────────────────────────────┐
  │ child_scope    cap = 1_500_000 uUSD ($1.50)   deadline = min(parent,   │
  │                chain = [child_scope, root_scope]        now + 600s)    │
  └──────────────┬───────────────────────────────────────┬─────────────────┘
                 │ parallel branch 1                     │ parallel branch 2
                 ▼                                       ▼
        ┌───────────────────┐                   ┌───────────────────┐
        │ Attempt A         │                   │ Attempt B         │
        │ Reserve atomically│                   │ Reserve atomically│
        │ across ALL scopes │                   │ across ALL scopes │
        └───────────────────┘                   └───────────────────┘
```

### 2.2 Atomic 3-Phase Ledger (`Reserve -> Execute / Top-Up -> Settle`)

```text
  ProgramRuntime        BudgetLedger (CP)       AttemptGateway         Worker
  ──────────────        ─────────────────       ──────────────         ──────
        │                       │                     │                   │
        │ 1. Reserve(key, est)  │                     │                   │
        │    across full chain  │                     │                   │
        ├──────────────────────▶│ CAS check every     │                   │
        │                       │ ancestor scope      │                   │
        │ ◀── OK (hold=est) ────┤                     │                   │
        │                       │                     │                   │
        │ 2. Mint AttemptToken(max_attempt_microusd, exp <= deadline)     │
        ├─────────────────────────────────────────────┼──────────────────▶│
        │                       │                     │                   │
  ════════════════════════  MULTI-TURN EXECUTION  ═════════════════════════
        │                       │                     │                   │
        │                       │  3. Top-Up(delta)   │ ◀── turn exceeds  │
        │                       │ ◀───────────────────┤     current hold  │
        │                       │ ──▶ OK / DENIED ───▶│ ──▶ continue/stop │
        │                       │                     │                   │
  ═══════════════════════════  SETTLEMENT  ════════════════════════════════
        │                       │                     │                   │
        │ 4. Settle(key, actual, dispatch_phase)      │                   │
        ├──────────────────────▶│ • Replay-idempotent │                   │
        │                       │ • Actual replaces   │                   │
        │                       │   hold; unused      │                   │
        │                       │   micro-USD freed   │                   │
        ▼                       ▼                     ▼                   ▼
```

### 2.3 Fail-Closed Settlement on `RE-10` `DispatchPhase`

```text
  Attempt Ends with Failure (RE-10 FailureDescriptor.dispatch_phase)
        │
        ├──▶ PRE_DISPATCH  ──▶ Work guaranteed NOT started
        │                      • Auto-release hold to 0 uUSD
        │                      • Safe to re-reserve on attempt=2
        │
        ├──▶ DISPATCHED    ──▶ Work ran or may have incurred cost
        │    or UNKNOWN        • RETAIN conservative hold (never silent TTL!)
        │                      • Release/adjust ONLY via:
        │                        1. Verified @op.reconcile receipt
        │                        2. Provider / gateway usage receipt
        │                        3. Audited operator reconciliation
        │
        └──▶ Retry (attempt=2) ──▶ Distinct ledger key (exec, call_key, 2)
                                   re-reserves and charges accurately
```

---

## 3. Normative Clauses (`B-01` .. `B-05`)

### `B-01` — Orthogonal to `WorkBudget` & Exact Integer Accounting
- Existing structural `WorkBudget` (`dispatches`, `children`, `depth`) stays
  intact and unmodified in responsibility.
- `ExecutionBudget` (`BudgetLedger` in `lumora/budgets/`) adds monetary, token,
  and wall-time caps recorded in `AdmissionRecord.budget` (`K-08`).
- All monetary quantities MUST be stored and computed as **exact integer
  micro-USD** (`int`, where `1_000_000 == $1.00`). Floating-point monetary
  arithmetic is **forbidden**.

### `B-02` — Monotonic Scope Chains
- Every execution carries an ordered ancestor scope chain
  `[self_scope?, ..., parent_scope, root_scope]`.
- Child Programs inherit all ancestor scopes automatically and may attach a
  narrower sub-cap; a child can NEVER widen an ancestor cap or extend an
  ancestor deadline.

### `B-03` — Atomic 3-Phase Ledger (`Reserve -> Execute/Top-Up -> Settle`)
- Every ledger entry is uniquely keyed by `(execution_id, call_key, attempt)`.
- **Phase 1 — Reserve:** Before dispatch, the Control Plane atomically reserves
  estimated spend across **every** scope in the ancestor chain so concurrent
  parallel branches (e.g., `lumora.map@1`) cannot overspend the parent or root
  cap.
- **Phase 2 — Execute / Top-Up:** Multi-turn Operations track spend against
  `AttemptToken.max_attempt_microusd` and request incremental top-ups through
  `AttemptGateway` (`S-05`) before starting another turn that would exceed the
  current hold.
- **Phase 3 — Settle:** Settlement is replay-idempotent for a given
  `(execution_id, call_key, attempt)` key. Real retries increment `attempt`
  (`attempt=2`), re-reserve cleanly, and settle independently so cumulative
  spend is always accurate.

### `B-04` — Conservative `OUTCOME_UNKNOWN` Holds
- Only affirmative `RE-10` `dispatch_phase == PRE_DISPATCH` (`K-10`) releases a
  ledger hold automatically.
- `DISPATCHED` and `UNKNOWN` MUST retain their conservative hold until settled
  by a verified `@op.reconcile` result, an authoritative provider/gateway usage
  receipt, or an audited operator reconciliation.
- Silent TTL expiry of holds under an active cap is **forbidden**.

### `B-05` — Failure Modes (`FAIL_FAST` vs. `GRACEFUL`) & Authoritative Deadlines
- Every budget scope configures an explicit exhaustion mode:
  - `FAIL_FAST` (default): immediately cancels active sibling work under the
    exhausted scope.
  - `GRACEFUL`: surfaces a typed, non-retryable `BudgetExceededError` to the
    parent Program on a sub-cap so the parent can run a fallback or summary
    branch within its remaining parent budget.
- Wall-time limits are persisted as **one absolute instant** computed once from
  authoritative `workflow.now()`:
  `deadline = min(parent_deadline, workflow_now + sub_cap.max_wall_seconds)`.
- Run Engine activity `start_to_close_timeout` and `AttemptToken.exp` are both
  clamped to `<= deadline`, and each host enforces remaining duration locally
  using its own monotonic clock (immune to cross-host wall-clock skew).
