"""Safe, structured execution error diagnostics for admitted executions (DP7c)."""

from lumora.admissions.errors import AdmissionError
from lumora.budgets.errors import BudgetExceededError, DeadlineExceededError
from lumora.executions.domain.budgets import WorkLimitExceeded
from lumora.operations.errors import (
    MediationContainmentError,
    OperationContractMismatchError,
    OperationExecutionError,
    OperationOutcomeUnknownError,
    OperationValidationError,
)

_MAX_DIAGNOSTIC_LEN = 300


def _truncate_diagnostic(message: str) -> str:
    clean = " ".join(message.split())
    return clean if len(clean) <= _MAX_DIAGNOSTIC_LEN else f"{clean[: _MAX_DIAGNOSTIC_LEN - 3]}..."


def sanitize_execution_error(exc: Exception) -> tuple[str, str]:
    """Map an execution exception to a structured, caller-safe (code, message) diagnostic."""
    if isinstance(exc, BudgetExceededError):
        return ("budget_exceeded", _truncate_diagnostic(str(exc)))
    if isinstance(exc, DeadlineExceededError):
        return ("deadline_exceeded", _truncate_diagnostic(str(exc)))
    if isinstance(exc, WorkLimitExceeded):
        return ("work_limit_exceeded", _truncate_diagnostic(str(exc)))
    if isinstance(exc, MediationContainmentError):
        return ("mediation_denied", _truncate_diagnostic(str(exc)))
    if isinstance(exc, OperationOutcomeUnknownError):
        return ("operation_outcome_unknown", _truncate_diagnostic(exc.failure.message))
    if isinstance(exc, OperationExecutionError):
        return (exc.failure.code or "operation_failed", _truncate_diagnostic(exc.failure.message))
    if isinstance(exc, (OperationValidationError, OperationContractMismatchError)):
        return ("operation_validation_error", _truncate_diagnostic(str(exc)))
    if isinstance(exc, AdmissionError):
        return ("admission_error", _truncate_diagnostic(str(exc)))
    return ("coordinator_error", "Execution failed due to an internal coordinator error")
