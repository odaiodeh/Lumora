"""Lumora v4 Operations package: bounded execution, mediation containment, and RE-10 delivery."""

from lumora.operations.context import (
    LocalApprovalPort,
    LocalBudgetPort,
    LocalCancelPort,
    LocalEventSink,
    LocalOperationContext,
    LocalSecretPort,
    LocalTracePort,
    RecordedEvent,
)
from lumora.operations.delivery import (
    DeliveryAction,
    DeliveryDecision,
    compute_backoff_seconds,
    compute_transport_max_attempts,
    evaluate_delivery_failure,
)
from lumora.operations.errors import (
    MediationContainmentError,
    OperationContractMismatchError,
    OperationError,
    OperationExecutionError,
    OperationOutcomeUnknownError,
    OperationReconciliationError,
    OperationValidationError,
)
from lumora.operations.invoker import OperationAttemptResult, OperationInvoker
from lumora.operations.mediation import (
    DEFAULT_PRIVILEGED_HOST_PORTS,
    ExecutionPlacement,
    MediationGate,
)
from lumora.operations.taint import TaintRedactor
from lumora.operations.tools import ResolvedTool, ToolSelectionResolver

__all__ = [
    "DEFAULT_PRIVILEGED_HOST_PORTS",
    "DeliveryAction",
    "DeliveryDecision",
    "ExecutionPlacement",
    "LocalApprovalPort",
    "LocalBudgetPort",
    "LocalCancelPort",
    "LocalEventSink",
    "LocalOperationContext",
    "LocalSecretPort",
    "LocalTracePort",
    "MediationContainmentError",
    "MediationGate",
    "OperationAttemptResult",
    "OperationContractMismatchError",
    "OperationError",
    "OperationExecutionError",
    "OperationInvoker",
    "OperationOutcomeUnknownError",
    "OperationReconciliationError",
    "OperationValidationError",
    "RecordedEvent",
    "ResolvedTool",
    "TaintRedactor",
    "ToolSelectionResolver",
    "compute_backoff_seconds",
    "compute_transport_max_attempts",
    "evaluate_delivery_failure",
]
