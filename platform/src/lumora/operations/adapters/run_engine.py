"""Outbound Run Engine RE-10 adapter: per-invocation max_attempts and DispatchPhase (K-10)."""

from collections.abc import Awaitable, Callable
from typing import Any

from pydantic import JsonValue
from runengine.coordination.ports import CoordinationOperations
from runengine.core.enums import DispatchPhase as EngineDispatchPhase
from runengine.core.enums import FailureOrigin as EngineFailureOrigin
from runengine.core.failure import FailureDescriptor
from runengine.invocation.errors import (
    InvocationApplicationError,
    InvocationContractError,
    InvocationInfrastructureError,
)
from runengine.invocation.models import InvocationOutcome, InvocationRequest

from lumora.operations.delivery import (
    DeliveryAction,
    compute_transport_max_attempts,
    evaluate_delivery_failure,
)
from lumora.operations.errors import (
    OperationExecutionError,
    OperationOutcomeUnknownError,
    OperationReconciliationError,
)
from lumora.sdk import (
    DispatchPhase,
    Effects,
    ExecutionFailure,
    FailureKind,
    ReconcileOutcome,
    ReconcileResult,
    RetryPolicy,
)

type ReconcileCallable = Callable[[int], Awaitable[ReconcileResult]]


def map_engine_dispatch_phase(phase: EngineDispatchPhase) -> DispatchPhase:
    """Map Run Engine RE-10 DispatchPhase into Lumora's fail-closed SDK DispatchPhase."""
    if phase == EngineDispatchPhase.PRE_DISPATCH:
        return DispatchPhase.PRE_DISPATCH
    if phase == EngineDispatchPhase.DISPATCHED:
        return DispatchPhase.DISPATCHED
    return DispatchPhase.UNKNOWN


def map_engine_failure(descriptor: FailureDescriptor) -> ExecutionFailure:
    """Translate Run Engine FailureDescriptor into a portable Lumora ExecutionFailure."""
    phase = map_engine_dispatch_phase(descriptor.dispatch_phase)
    if descriptor.origin == EngineFailureOrigin.CONTRACT:
        kind = (
            FailureKind.VALIDATION_ERROR
            if phase is DispatchPhase.PRE_DISPATCH
            else FailureKind.CONTRACT_MISMATCH
        )
        retryable = False
    elif descriptor.origin == EngineFailureOrigin.INFRASTRUCTURE:
        kind = (
            FailureKind.PRE_DISPATCH_ERROR
            if phase is DispatchPhase.PRE_DISPATCH
            else FailureKind.EXECUTION_ERROR
        )
        retryable = descriptor.retryable is not False
    else:
        kind = (
            FailureKind.PRE_DISPATCH_ERROR
            if phase is DispatchPhase.PRE_DISPATCH
            else FailureKind.EXECUTION_ERROR
        )
        retryable = False

    return ExecutionFailure(
        kind=kind,
        message=descriptor.message,
        dispatch_phase=phase,
        retryable=retryable,
        code=descriptor.code or descriptor.error_type,
        details=dict(descriptor.details),
    )


def build_re10_invocation_request(
    function: Callable[..., Any],
    *,
    invocation_id: str,
    attempt: int,
    effects: Effects,
    retry_policy: RetryPolicy,
    args: list[JsonValue] | None = None,
    kwargs: dict[str, JsonValue] | None = None,
    metadata: dict[str, JsonValue] | None = None,
    start_to_close_timeout: float | None = None,
    schedule_to_start_timeout: float | None = None,
    manage_retries_in_lumora: bool = True,
) -> InvocationRequest:
    """Build a Run Engine RE-10 InvocationRequest with fail-closed max_attempts=1 for UNSAFE."""
    transport_max = (
        1 if manage_retries_in_lumora else compute_transport_max_attempts(effects, retry_policy)
    )
    if effects in (Effects.UNSAFE, Effects.RECONCILABLE):
        transport_max = 1
    return InvocationRequest.create(
        function,
        invocation_id=invocation_id,
        attempt=attempt,
        max_attempts=transport_max,
        start_to_close_timeout=start_to_close_timeout,
        schedule_to_start_timeout=schedule_to_start_timeout,
        args=args,
        kwargs=kwargs,
        metadata=metadata,
    )


async def execute_with_re10_delivery(
    operations: CoordinationOperations,
    function: Callable[..., Any],
    *,
    invocation_id: str,
    effects: Effects,
    retry_policy: RetryPolicy,
    kwargs: dict[str, JsonValue] | None = None,
    metadata: dict[str, JsonValue] | None = None,
    start_to_close_timeout: float | None = None,
    schedule_to_start_timeout: float | None = None,
    reconcile_fn: ReconcileCallable | None = None,
) -> JsonValue:
    """Dispatch an Operation via Run Engine RE-10 with fail-closed retry & reconciliation."""
    attempt = 1
    while True:
        req = build_re10_invocation_request(
            function,
            invocation_id=invocation_id,
            attempt=attempt,
            effects=effects,
            retry_policy=retry_policy,
            kwargs=kwargs,
            metadata=metadata,
            start_to_close_timeout=start_to_close_timeout,
            schedule_to_start_timeout=schedule_to_start_timeout,
            manage_retries_in_lumora=True,
        )
        failure = await _run_single_attempt(operations, req)
        if isinstance(failure, InvocationOutcome):
            return failure.value

        decision = evaluate_delivery_failure(
            effects=effects,
            policy=retry_policy,
            attempt=attempt,
            failure=failure,
            supports_reconcile=reconcile_fn is not None,
        )
        if decision.action in (DeliveryAction.RETRY_PRE_DISPATCH, DeliveryAction.RETRY_SAFE):
            assert decision.next_attempt is not None
            if decision.backoff_seconds and decision.backoff_seconds > 0:
                await operations.sleep(decision.backoff_seconds)
            attempt = decision.next_attempt
            continue

        if decision.action is DeliveryAction.RECONCILE:
            assert reconcile_fn is not None
            return await _run_reconciliation(reconcile_fn, attempt, decision.failure)

        if decision.action is DeliveryAction.OUTCOME_UNKNOWN:
            raise OperationOutcomeUnknownError(decision.failure)

        raise OperationExecutionError(decision.failure)


async def _run_single_attempt(
    operations: CoordinationOperations,
    request: InvocationRequest,
) -> InvocationOutcome | ExecutionFailure:
    try:
        outcome = await operations.execute(request)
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


async def _run_reconciliation(
    reconcile_fn: ReconcileCallable,
    attempt: int,
    original_failure: ExecutionFailure,
) -> JsonValue:
    rec = await reconcile_fn(attempt)
    if rec.outcome is ReconcileOutcome.SUCCEEDED:
        return rec.output
    if rec.outcome is ReconcileOutcome.FAILED:
        raise OperationReconciliationError(
            ExecutionFailure(
                kind=FailureKind.EXECUTION_ERROR,
                message=rec.message or original_failure.message,
                dispatch_phase=original_failure.dispatch_phase,
                retryable=False,
                code="RECONCILED_FAILED",
            )
        )
    raise OperationOutcomeUnknownError(
        ExecutionFailure(
            kind=FailureKind.OUTCOME_UNKNOWN,
            message=rec.message or original_failure.message,
            dispatch_phase=original_failure.dispatch_phase,
            retryable=False,
            code="RECONCILE_STILL_UNKNOWN",
        )
    )
