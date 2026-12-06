"""Portable Run Engine Local & Temporal callables for RE-10 delivery verification."""

import asyncio
from pathlib import Path

from pydantic import JsonValue
from runengine.coordination.ports import CoordinationOperations

from lumora.operations.adapters.run_engine import execute_with_re10_delivery
from lumora.operations.errors import OperationOutcomeUnknownError
from lumora.sdk import Effects, ReconcileOutcome, ReconcileResult, RetryPolicy


def _record_call(counter_file: str, label: str) -> int:
    path = Path(counter_file)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(f"{label}\n")
    return len(path.read_text(encoding="utf-8").splitlines())


async def fail_dispatched_once(counter_file: str) -> dict[str, JsonValue]:
    """Always executes and raises an application error (DISPATCHED phase)."""
    count = _record_call(counter_file, "dispatched_fail")
    raise RuntimeError(f"boom after execution (call #{count})")


async def slow_timeout_task(counter_file: str, sleep_seconds: float = 5.0) -> dict[str, JsonValue]:
    """Records start then sleeps longer than start_to_close_timeout (UNKNOWN phase)."""
    _record_call(counter_file, "slow_timeout")
    await asyncio.sleep(sleep_seconds)
    return {"done": True}


async def succeed_after_pre_dispatch(counter_file: str) -> dict[str, JsonValue]:
    """Executed only once after a genuine dispatcher PRE_DISPATCH failure is retried."""
    count = _record_call(counter_file, "ran_after_pre_dispatch")
    return {"recovered": True, "calls": count}


async def reconcile_after_unknown_probe(counter_file: str) -> dict[str, JsonValue]:
    """Reconciliation worker function proving @op.reconcile runs after UNKNOWN timeout."""
    count = _record_call(counter_file, "reconciled")
    return {"reconciled": True, "total_events": count}


async def coord_unsafe_dispatched_fail(
    ops: CoordinationOperations,
    inputs: dict[str, JsonValue],
) -> dict[str, JsonValue]:
    """Coordinator testing Effects.UNSAFE + DISPATCHED -> OUTCOME_UNKNOWN with 0 auto-retries."""
    counter_file = str(inputs["counter_file"])
    try:
        await execute_with_re10_delivery(
            ops,
            fail_dispatched_once,
            invocation_id="unsafe-dispatched",
            effects=Effects.UNSAFE,
            retry_policy=RetryPolicy(max_attempts=3, initial_backoff_seconds=0.05),
            kwargs={"counter_file": counter_file},
        )
    except OperationOutcomeUnknownError as exc:
        return {
            "kind": exc.failure.kind.value,
            "dispatch_phase": exc.failure.dispatch_phase.value,
            "retryable": exc.failure.retryable,
        }
    return {"unexpected": True}


async def coord_unsafe_timeout_unknown(
    ops: CoordinationOperations,
    inputs: dict[str, JsonValue],
) -> dict[str, JsonValue]:
    """Coordinator testing Effects.UNSAFE + START_TO_CLOSE timeout -> UNKNOWN + max_attempts=1."""
    counter_file = str(inputs["counter_file"])
    try:
        await execute_with_re10_delivery(
            ops,
            slow_timeout_task,
            invocation_id="unsafe-timeout",
            effects=Effects.UNSAFE,
            retry_policy=RetryPolicy(max_attempts=3, initial_backoff_seconds=0.05),
            kwargs={"counter_file": counter_file, "sleep_seconds": 5.0},
            start_to_close_timeout=0.4,
        )
    except OperationOutcomeUnknownError as exc:
        return {
            "kind": exc.failure.kind.value,
            "dispatch_phase": exc.failure.dispatch_phase.value,
            "retryable": exc.failure.retryable,
        }
    return {"unexpected": True}


async def coord_unsafe_pre_dispatch_retry(
    ops: CoordinationOperations,
    inputs: dict[str, JsonValue],
) -> dict[str, JsonValue]:
    """Coordinator proving PRE_DISPATCH permits policy-authorized retry even for Effects.UNSAFE."""
    counter_file = str(inputs["counter_file"])
    result = await execute_with_re10_delivery(
        ops,
        succeed_after_pre_dispatch,
        invocation_id="unsafe-pre-dispatch",
        effects=Effects.UNSAFE,
        retry_policy=RetryPolicy(max_attempts=3, initial_backoff_seconds=0.05),
        kwargs={"counter_file": counter_file},
    )
    return {"result": result}


async def coord_reconcilable_timeout_recovers(
    ops: CoordinationOperations,
    inputs: dict[str, JsonValue],
) -> dict[str, JsonValue]:
    """Coordinator proving Effects.RECONCILABLE triggers @op.reconcile on UNKNOWN timeout."""
    counter_file = str(inputs["counter_file"])

    async def _reconcile(_attempt: int) -> ReconcileResult:
        out = await execute_with_re10_delivery(
            ops,
            reconcile_after_unknown_probe,
            invocation_id="reconcile-check",
            effects=Effects.PURE,
            retry_policy=RetryPolicy(max_attempts=1),
            kwargs={"counter_file": counter_file},
        )
        return ReconcileResult(
            outcome=ReconcileOutcome.SUCCEEDED,
            output=out,
            message="reconciled via probe",
        )

    result = await execute_with_re10_delivery(
        ops,
        slow_timeout_task,
        invocation_id="reconcilable-timeout",
        effects=Effects.RECONCILABLE,
        retry_policy=RetryPolicy(max_attempts=3, initial_backoff_seconds=0.05),
        kwargs={"counter_file": counter_file, "sleep_seconds": 5.0},
        start_to_close_timeout=0.4,
        reconcile_fn=_reconcile,
    )
    return {"result": result}
