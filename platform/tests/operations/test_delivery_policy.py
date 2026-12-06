"""Pure unit tests for RE-10 fail-closed delivery policy matrix (K-10, B-04)."""

import pytest

from lumora.operations import (
    DeliveryAction,
    compute_transport_max_attempts,
    evaluate_delivery_failure,
)
from lumora.sdk import DispatchPhase, Effects, ExecutionFailure, FailureKind, RetryPolicy

pytestmark = pytest.mark.unit


def test_delivery_decision_matrix_enforces_k10_fail_closed_rules():
    policy = RetryPolicy(max_attempts=3, initial_backoff_seconds=0.5)
    assert compute_transport_max_attempts(Effects.UNSAFE, policy) == 1
    assert compute_transport_max_attempts(Effects.RECONCILABLE, policy) == 1
    assert compute_transport_max_attempts(Effects.PURE, policy) == 3
    assert compute_transport_max_attempts(Effects.IDEMPOTENT, policy) == 3

    pre_fail = ExecutionFailure(
        kind=FailureKind.PRE_DISPATCH_ERROR,
        message="queue timeout",
        dispatch_phase=DispatchPhase.PRE_DISPATCH,
        retryable=True,
    )
    dec_pre = evaluate_delivery_failure(
        effects=Effects.UNSAFE, policy=policy, attempt=1, failure=pre_fail
    )
    assert dec_pre.action is DeliveryAction.RETRY_PRE_DISPATCH
    assert dec_pre.next_attempt == 2

    for phase in (DispatchPhase.DISPATCHED, DispatchPhase.UNKNOWN):
        fail = ExecutionFailure(
            kind=FailureKind.EXECUTION_ERROR,
            message="network drop",
            dispatch_phase=phase,
            retryable=True,
        )
        dec = evaluate_delivery_failure(
            effects=Effects.UNSAFE, policy=policy, attempt=1, failure=fail
        )
        assert dec.action is DeliveryAction.OUTCOME_UNKNOWN
        assert dec.failure.kind is FailureKind.OUTCOME_UNKNOWN
        assert dec.failure.retryable is False
        assert dec.failure.dispatch_phase is phase

    unknown_fail = ExecutionFailure(
        kind=FailureKind.EXECUTION_ERROR,
        message="heartbeat lost",
        dispatch_phase=DispatchPhase.UNKNOWN,
        retryable=True,
    )
    dec_rec = evaluate_delivery_failure(
        effects=Effects.RECONCILABLE,
        policy=policy,
        attempt=1,
        failure=unknown_fail,
        supports_reconcile=True,
    )
    assert dec_rec.action is DeliveryAction.RECONCILE

    dec_no_rec = evaluate_delivery_failure(
        effects=Effects.RECONCILABLE,
        policy=policy,
        attempt=1,
        failure=unknown_fail,
        supports_reconcile=False,
    )
    assert dec_no_rec.action is DeliveryAction.OUTCOME_UNKNOWN

    dec_pure = evaluate_delivery_failure(
        effects=Effects.PURE, policy=policy, attempt=1, failure=unknown_fail
    )
    assert dec_pure.action is DeliveryAction.RETRY_SAFE
    assert dec_pure.next_attempt == 2

    non_retryable_pre = ExecutionFailure(
        kind=FailureKind.PRE_DISPATCH_ERROR,
        message="permanent pre-dispatch refusal",
        dispatch_phase=DispatchPhase.PRE_DISPATCH,
        retryable=False,
    )
    assert (
        evaluate_delivery_failure(
            effects=Effects.UNSAFE, policy=policy, attempt=1, failure=non_retryable_pre
        ).action
        is DeliveryAction.FAIL
    )

    non_retryable_unknown = ExecutionFailure(
        kind=FailureKind.EXECUTION_ERROR,
        message="non-retryable",
        dispatch_phase=DispatchPhase.UNKNOWN,
        retryable=False,
    )
    assert (
        evaluate_delivery_failure(
            effects=Effects.PURE, policy=policy, attempt=1, failure=non_retryable_unknown
        ).action
        is DeliveryAction.FAIL
    )

    for kind in (FailureKind.CONTRACT_MISMATCH, FailureKind.DEADLINE_EXCEEDED):
        post_fail = ExecutionFailure(
            kind=kind,
            message="failed after dispatch",
            dispatch_phase=DispatchPhase.DISPATCHED,
            retryable=False,
        )
        assert (
            evaluate_delivery_failure(
                effects=Effects.UNSAFE, policy=policy, attempt=1, failure=post_fail
            ).action
            is DeliveryAction.OUTCOME_UNKNOWN
        )
        assert (
            evaluate_delivery_failure(
                effects=Effects.RECONCILABLE,
                policy=policy,
                attempt=1,
                failure=post_fail,
                supports_reconcile=True,
            ).action
            is DeliveryAction.RECONCILE
        )
