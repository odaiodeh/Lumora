"""Shared Run Engine ProgramRuntime models and per-attempt budgeted RE-10 dispatch helpers."""

import asyncio
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

from pydantic import JsonValue
from runengine.coordination import RunHandle
from runengine.coordination.ports import CoordinationOperations
from runengine.invocation.errors import (
    InvocationApplicationError,
    InvocationContractError,
    InvocationInfrastructureError,
)
from runengine.invocation.models import InvocationOutcome

from lumora.operations.adapters.run_engine import (
    build_re10_invocation_request,
    map_engine_failure,
)
from lumora.operations.delivery import DeliveryAction, evaluate_delivery_failure
from lumora.operations.errors import (
    OperationExecutionError,
    OperationOutcomeUnknownError,
    OperationReconciliationError,
)
from lumora.programs.call_support import adapt_slot_output
from lumora.programs.occurrences import StepOccurrenceStatus
from lumora.programs.ports import ExecutionBudgetHook
from lumora.sdk import (
    DispatchPhase,
    Effects,
    ExecutionFailure,
    FailureKind,
    ReconcileOutcome,
    RetryPolicy,
)


@dataclass(frozen=True)
class PinnedChildRevision:
    """Owner-verified pinned child revision snapshot passed into RunEngineProgramRuntime."""

    coordinator_key: str
    config: dict[str, JsonValue]
    owner_id: str


@dataclass(frozen=True)
class PinnedOperationDelivery:
    """Frozen delivery metadata captured from RevisionManifest for replay determinism."""

    effects: Effects
    supports_reconcile: bool = False


class TrackedChildHandle:
    """ChildExecutionHandle wrapping a Run Engine durable RunHandle with occurrence tracking."""

    def __init__(
        self,
        handle: RunHandle,
        *,
        runtime: Any,
        occ_key: str,
        call_key: str,
        adapter: Any,
    ) -> None:
        self._handle = handle
        self._runtime = runtime
        self._occ_key = occ_key
        self._call_key = call_key
        self._adapter = adapter

    @property
    def execution_id(self) -> str:
        return self._handle.run_id

    async def result(self) -> Any:
        try:
            val = await self._handle.result()
            await self._runtime.record_child_finish(
                occurrence_key=self._occ_key,
                call_key=self._call_key,
                status=StepOccurrenceStatus.COMPLETED,
                child_execution_id=self.execution_id,
            )
            return adapt_slot_output(self._runtime.catalog, self._adapter, val)
        except Exception as exc:
            await self._runtime.record_child_finish(
                occurrence_key=self._occ_key,
                call_key=self._call_key,
                status=StepOccurrenceStatus.FAILED,
                child_execution_id=self.execution_id,
                error_message=str(exc)[:512],
            )
            raise

    async def cancel(self, *, reason: str = "") -> None:
        await self._handle.cancel()
        await self._runtime.record_child_finish(
            occurrence_key=self._occ_key,
            call_key=self._call_key,
            status=StepOccurrenceStatus.CANCELLED,
            child_execution_id=self.execution_id,
            error_message=reason[:512] if reason else None,
        )


def _extract_worker_usage(outcome: InvocationOutcome) -> tuple[JsonValue, int, int]:
    """Extract authoritative worker cost/token usage receipt from an InvocationOutcome."""
    value = outcome.value
    usage_map: Mapping[str, Any] | None = None
    if isinstance(value, Mapping) and isinstance(value.get("_lumora_budget_usage"), Mapping):
        usage_map = value["_lumora_budget_usage"]
        value = {k: v for k, v in value.items() if k != "_lumora_budget_usage"}
    elif isinstance(value, Mapping) and isinstance(value.get("usage"), list):
        total_cost = 0
        total_tokens = 0
        for item in value["usage"]:
            if isinstance(item, Mapping):
                total_cost += max(0, int(item.get("cost_microusd", 0) or 0))
                total_tokens += max(0, int(item.get("input_tokens", 0) or 0)) + max(
                    0, int(item.get("output_tokens", 0) or 0)
                )
        return value, total_cost, total_tokens
    else:
        meta = getattr(outcome, "metadata", None)
        if isinstance(meta, Mapping) and isinstance(meta.get("budget_usage"), Mapping):
            usage_map = meta["budget_usage"]
    if usage_map is None:
        return value, 0, 0
    cost = int(usage_map.get("cost_microusd", 0) or 0)
    tokens = int(usage_map.get("tokens", 0) or 0)
    if tokens == 0:
        tokens = int(usage_map.get("input_tokens", 0) or 0) + int(
            usage_map.get("output_tokens", 0) or 0
        )
    return value, max(0, cost), max(0, tokens)


async def _reserve_durable_attempt(
    budget_hook: ExecutionBudgetHook | None,
    *,
    run_id: str,
    call_key: str,
    attempt: int,
    requested_timeout: float | None,
) -> float | None:
    if budget_hook is None:
        return requested_timeout
    budget_hook.check_deadline()
    await budget_hook.reserve(execution_id=run_id, call_key=call_key, attempt=attempt)
    try:
        return budget_hook.remaining_timeout(requested_timeout)
    except BaseException:
        await budget_hook.settle(
            execution_id=run_id,
            call_key=call_key,
            attempt=attempt,
            succeeded=False,
            actual_cost_microusd=None,
            actual_tokens=0,
            dispatch_phase=DispatchPhase.PRE_DISPATCH,
        )
        raise


async def _run_durable_attempt(
    ops: CoordinationOperations,
    worker: Callable[..., Any],
    *,
    call_key: str,
    attempt: int,
    delivery: PinnedOperationDelivery,
    retry_policy: RetryPolicy,
    worker_kwargs: dict[str, JsonValue],
    effective_timeout: float | None,
) -> InvocationOutcome | ExecutionFailure:
    req = build_re10_invocation_request(
        worker,
        invocation_id=f"{ops.run_id}:{call_key}",
        attempt=attempt,
        effects=delivery.effects,
        retry_policy=retry_policy,
        kwargs=worker_kwargs,
        start_to_close_timeout=effective_timeout,
        manage_retries_in_lumora=True,
    )
    try:
        outcome = await ops.execute(req)
    except (
        InvocationApplicationError,
        InvocationContractError,
        InvocationInfrastructureError,
    ) as exc:
        if exc.failure is not None:
            return map_engine_failure(exc.failure)
        return ExecutionFailure(
            kind=FailureKind.EXECUTION_ERROR,
            message=str(exc) or type(exc).__name__,
            dispatch_phase=DispatchPhase.UNKNOWN,
            retryable=False,
        )
    if outcome.success:
        return outcome
    assert outcome.failure is not None
    return map_engine_failure(outcome.failure)


async def _reconcile_durable_attempt(
    reconcile_fn: Callable[[int], Any],
    *,
    run_id: str,
    call_key: str,
    attempt: int,
    original_failure: ExecutionFailure,
    budget_hook: ExecutionBudgetHook | None,
) -> JsonValue:
    rec = await reconcile_fn(attempt)
    if rec.outcome is ReconcileOutcome.SUCCEEDED:
        if budget_hook is not None and (
            rec.actual_cost_microusd is not None or rec.actual_tokens is not None
        ):
            await budget_hook.reconcile_hold(
                execution_id=run_id,
                call_key=call_key,
                attempt=attempt,
                actual_cost_microusd=(
                    int(rec.actual_cost_microusd) if rec.actual_cost_microusd is not None else None
                ),
                actual_tokens=int(rec.actual_tokens) if rec.actual_tokens is not None else None,
                receipt_id=f"reconcile:{run_id}:{call_key}:{attempt}",
            )
        return rec.output
    if rec.outcome is ReconcileOutcome.FAILED:
        raise OperationReconciliationError(
            ExecutionFailure(
                kind=FailureKind.EXECUTION_ERROR,
                message=rec.message or original_failure.message,
                dispatch_phase=DispatchPhase.DISPATCHED,
                retryable=False,
            )
        )
    raise OperationOutcomeUnknownError(original_failure)


async def _settle_durable_failure(
    budget_hook: ExecutionBudgetHook | None,
    *,
    run_id: str,
    call_key: str,
    attempt: int,
    dispatch_phase: DispatchPhase,
) -> None:
    if budget_hook is None:
        return
    await budget_hook.settle(
        execution_id=run_id,
        call_key=call_key,
        attempt=attempt,
        succeeded=False,
        actual_cost_microusd=None,
        actual_tokens=0,
        dispatch_phase=dispatch_phase,
    )


async def execute_budgeted_re10(
    ops: CoordinationOperations,
    worker: Callable[..., Any],
    *,
    call_key: str,
    delivery: PinnedOperationDelivery,
    retry_policy: RetryPolicy,
    reconcile_fn: Callable[[int], Any] | None,
    worker_kwargs: dict[str, JsonValue],
    requested_timeout: float | None,
    budget_hook: ExecutionBudgetHook | None,
) -> Any:
    """Execute durable RE-10 attempts with per-attempt budget reserve/settle & bounded retry."""
    attempt = 1
    while True:
        eff_timeout = await _reserve_durable_attempt(
            budget_hook,
            run_id=ops.run_id,
            call_key=call_key,
            attempt=attempt,
            requested_timeout=requested_timeout,
        )
        try:
            outcome_or_failure = await _run_durable_attempt(
                ops,
                worker,
                call_key=call_key,
                attempt=attempt,
                delivery=delivery,
                retry_policy=retry_policy,
                worker_kwargs=worker_kwargs,
                effective_timeout=eff_timeout,
            )
        except asyncio.CancelledError:
            await _settle_durable_failure(
                budget_hook, run_id=ops.run_id, call_key=call_key,
                attempt=attempt, dispatch_phase=DispatchPhase.UNKNOWN,
            )
            raise

        if isinstance(outcome_or_failure, InvocationOutcome):
            result, cost, tokens = _extract_worker_usage(outcome_or_failure)
            if budget_hook is not None:
                await budget_hook.settle(
                    execution_id=ops.run_id, call_key=call_key, attempt=attempt,
                    succeeded=True, actual_cost_microusd=cost, actual_tokens=tokens,
                    dispatch_phase=DispatchPhase.DISPATCHED,
                )
            return result

        await _settle_durable_failure(
            budget_hook, run_id=ops.run_id, call_key=call_key,
            attempt=attempt, dispatch_phase=outcome_or_failure.dispatch_phase,
        )
        decision = evaluate_delivery_failure(
            effects=delivery.effects,
            policy=retry_policy,
            attempt=attempt,
            failure=outcome_or_failure,
            supports_reconcile=reconcile_fn is not None,
        )
        if decision.action in (DeliveryAction.RETRY_PRE_DISPATCH, DeliveryAction.RETRY_SAFE):
            assert decision.next_attempt is not None
            if decision.backoff_seconds and decision.backoff_seconds > 0:
                if budget_hook is not None:
                    await budget_hook.bounded_sleep(decision.backoff_seconds, ops.sleep)
                else:
                    await ops.sleep(decision.backoff_seconds)
            attempt = decision.next_attempt
            continue
        if decision.action is DeliveryAction.RECONCILE:
            assert reconcile_fn is not None
            return await _reconcile_durable_attempt(
                reconcile_fn,
                run_id=ops.run_id,
                call_key=call_key,
                attempt=attempt,
                original_failure=decision.failure,
                budget_hook=budget_hook,
            )
        if decision.action is DeliveryAction.OUTCOME_UNKNOWN:
            raise OperationOutcomeUnknownError(decision.failure)
        raise OperationExecutionError(decision.failure)
