"""Lumora v4 unified AdmitExecution and immutable AdmissionRecord (DP7c, K-08)."""

from lumora.admissions.diagnostics import sanitize_execution_error
from lumora.admissions.errors import (
    AdmissionConflictError,
    AdmissionDeniedError,
    AdmissionError,
    AdmissionNotFoundError,
    AdmissionValidationError,
)
from lumora.admissions.memory import InMemoryAdmissionStore
from lumora.admissions.models import (
    AdmissionRecord,
    AdmitExecutionRequest,
    ExecutionLifecycleRecord,
    ExecutionRunStatus,
    compute_admission_digest,
    compute_policy_digest,
    extract_connection_requirement,
    verify_admission_record_integrity,
)
from lumora.admissions.ports import (
    AdmissionPolicyHook,
    AdmissionStore,
    AdmittedProgramLauncher,
    ExecutionObserverAuthorizer,
    ProgramExecutionAuthorizer,
)
from lumora.admissions.runner import (
    AdmittedExecutionResult,
    AdmittedExecutionRunner,
)
from lumora.admissions.service import AdmitExecution

__all__ = [
    "AdmissionConflictError",
    "AdmissionDeniedError",
    "AdmissionError",
    "AdmissionNotFoundError",
    "AdmissionPolicyHook",
    "AdmissionRecord",
    "AdmissionStore",
    "AdmissionValidationError",
    "AdmitExecution",
    "AdmitExecutionRequest",
    "AdmittedExecutionResult",
    "AdmittedExecutionRunner",
    "AdmittedProgramLauncher",
    "ExecutionLifecycleRecord",
    "ExecutionObserverAuthorizer",
    "ExecutionRunStatus",
    "InMemoryAdmissionStore",
    "ProgramExecutionAuthorizer",
    "compute_admission_digest",
    "compute_policy_digest",
    "extract_connection_requirement",
    "sanitize_execution_error",
    "verify_admission_record_integrity",
]
