"""Fail-closed RE-10 delivery and retry policy for Operations (K-10, B-04)."""

from enum import StrEnum

from lumora.sdk import (
    DispatchPhase,
    Effects,
    ExecutionFailure,
    FailureKind,
    RetryPolicy,
    SdkModel,
)


class DeliveryAction(StrEnum):
    """Authoritative Lumora control decision after a single attempt fails."""

    RETRY_PRE_DISPATCH = "retry_pre_dispatch"
    RETRY_SAFE = "retry_safe"
    RECONCILE = "reconcile"
    OUTCOME_UNKNOWN = "outcome_unknown"
    FAIL = "fail"


class DeliveryDecision(SdkModel):
    """Structured retry/reconcile/failure decision governed by RE-10 DispatchPhase."""

    action: DeliveryAction
    failure: ExecutionFailure
    next_attempt: int | None = None
    backoff_seconds: float | None = None


def compute_transport_max_attempts(effects: Effects, policy: RetryPolicy) -> int:
    """Return Run Engine RE-10 per-invocation max_attempts (always 1 for UNSAFE/RECONCILABLE)."""
    if effects in (Effects.UNSAFE, Effects.RECONCILABLE):
        return 1
    return max(1, policy.max_attempts)


def compute_backoff_seconds(policy: RetryPolicy, attempt: int) -> float:
    """Compute bounded exponential backoff before retrying after attempt ``attempt``."""
    raw = policy.initial_backoff_seconds * (policy.backoff_coefficient ** max(0, attempt - 1))
    return float(min(policy.max_backoff_seconds, raw))


def evaluate_delivery_failure(
    *,
    effects: Effects,
    policy: RetryPolicy,
    attempt: int,
    failure: ExecutionFailure,
    supports_reconcile: bool = False,
) -> DeliveryDecision:
    """Evaluate a failed attempt against K-10 fail-closed Effects x DispatchPhase rules."""
    phase = failure.dispatch_phase
    non_retryable_kinds = {
        FailureKind.POLICY_DENIED,
        FailureKind.AUTH_REQUIRED,
        FailureKind.BUDGET_EXCEEDED,
        FailureKind.DEADLINE_EXCEEDED,
        FailureKind.CANCELLED,
        FailureKind.VALIDATION_ERROR,
        FailureKind.CONTRACT_MISMATCH,
    }

    # Affirmative PRE_DISPATCH proof: worker never started -> retry ONLY if explicitly retryable.
    if phase is DispatchPhase.PRE_DISPATCH:
        if (
            failure.kind not in non_retryable_kinds
            and failure.retryable
            and attempt < policy.max_attempts
        ):
            return DeliveryDecision(
                action=DeliveryAction.RETRY_PRE_DISPATCH,
                failure=failure,
                next_attempt=attempt + 1,
                backoff_seconds=compute_backoff_seconds(policy, attempt),
            )
        return DeliveryDecision(
            action=DeliveryAction.FAIL,
            failure=failure.model_copy(update={"retryable": False}),
        )

    # DISPATCHED or UNKNOWN (fail-closed default): side effects may have occurred regardless of
    # failure kind (including DEADLINE_EXCEEDED, CANCELLED, BUDGET_EXCEEDED, CONTRACT_MISMATCH).
    if effects is Effects.UNSAFE:
        unknown_failure = ExecutionFailure(
            kind=FailureKind.OUTCOME_UNKNOWN,
            message=failure.message,
            dispatch_phase=phase,
            retryable=False,
            code=failure.code or "OUTCOME_UNKNOWN",
            details=dict(failure.details),
        )
        return DeliveryDecision(action=DeliveryAction.OUTCOME_UNKNOWN, failure=unknown_failure)

    if effects is Effects.RECONCILABLE:
        if supports_reconcile:
            return DeliveryDecision(
                action=DeliveryAction.RECONCILE,
                failure=failure.model_copy(update={"retryable": False}),
            )
        unknown_failure = ExecutionFailure(
            kind=FailureKind.OUTCOME_UNKNOWN,
            message=f"{failure.message} (no @op.reconcile handler available)",
            dispatch_phase=phase,
            retryable=False,
            code=failure.code or "OUTCOME_UNKNOWN",
            details=dict(failure.details),
        )
        return DeliveryDecision(action=DeliveryAction.OUTCOME_UNKNOWN, failure=unknown_failure)

    # PURE or IDEMPOTENT: retry ONLY if failure.retryable is explicitly True and kind permits it.
    if (
        failure.kind not in non_retryable_kinds
        and failure.retryable
        and attempt < policy.max_attempts
    ):
        return DeliveryDecision(
            action=DeliveryAction.RETRY_SAFE,
            failure=failure,
            next_attempt=attempt + 1,
            backoff_seconds=compute_backoff_seconds(policy, attempt),
        )
    return DeliveryDecision(
        action=DeliveryAction.FAIL,
        failure=failure.model_copy(update={"retryable": False}),
    )
