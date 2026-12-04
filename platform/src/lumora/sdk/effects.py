"""Fail-closed effect, mediation, dispatch-phase, and failure classifications (K-10)."""

from enum import StrEnum

from pydantic import Field, JsonValue

from lumora.sdk.keys import SdkModel


class Effects(StrEnum):
    """Side-effect classification for @operation_type (fail-closed default: UNSAFE)."""

    PURE = "pure"
    IDEMPOTENT = "idempotent"
    RECONCILABLE = "reconcilable"
    UNSAFE = "unsafe"


class Mediation(StrEnum):
    """Tool/loop mediation level for @operation_type (fail-closed default: NONE)."""

    FULL = "full"
    NONE = "none"


class DispatchPhase(StrEnum):
    """RE-10 fail-closed delivery phase (default: UNKNOWN)."""

    PRE_DISPATCH = "pre_dispatch"
    DISPATCHED = "dispatched"
    UNKNOWN = "unknown"


class FailureKind(StrEnum):
    """Canonical failure taxonomy surfaced across Operations, Programs, and Admissions."""

    VALIDATION_ERROR = "validation_error"
    POLICY_DENIED = "policy_denied"
    AUTH_REQUIRED = "auth_required"
    BUDGET_EXCEEDED = "budget_exceeded"
    DEADLINE_EXCEEDED = "deadline_exceeded"
    CANCELLED = "cancelled"
    PRE_DISPATCH_ERROR = "pre_dispatch_error"
    EXECUTION_ERROR = "execution_error"
    OUTCOME_UNKNOWN = "outcome_unknown"
    RECONCILIATION_FAILED = "reconciliation_failed"
    CONTRACT_MISMATCH = "contract_mismatch"
    UNKNOWN = "unknown"


class ExecutionFailure(SdkModel):
    """Portable, structured failure payload safe for history and UI observation."""

    kind: FailureKind
    message: str
    dispatch_phase: DispatchPhase = DispatchPhase.UNKNOWN
    retryable: bool = False
    code: str | None = None
    details: dict[str, JsonValue] = Field(default_factory=dict)
