"""Operation execution, mediation, contract, and RE-10 delivery errors (DP4)."""

from lumora.sdk import ExecutionFailure


class OperationError(Exception):
    """Base error for Lumora v4 Operation execution and delivery."""


class OperationValidationError(OperationError):
    """Operation config or input payload failed validation."""


class OperationContractMismatchError(OperationError):
    """Operation output or contract binding violated its EffectiveShape."""


class MediationContainmentError(OperationError):
    """Fail-closed violation of ADR-0002 S-01/S-02 mediation or trust-tier containment."""


class OperationExecutionError(OperationError):
    """Structured failure raised when an Operation attempt or delivery terminates in error."""

    def __init__(self, failure: ExecutionFailure) -> None:
        self.failure = failure
        super().__init__(failure.message)


class OperationOutcomeUnknownError(OperationExecutionError):
    """Raised when an Effects.UNSAFE or unreconciled op fails with DISPATCHED/UNKNOWN phase."""


class OperationReconciliationError(OperationExecutionError):
    """Raised when an @op.reconcile handler fails or cannot resolve attempt outcome."""
