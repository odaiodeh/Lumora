"""Typed error hierarchy for lumora.admissions (DP7c, K-08, S-03)."""


class AdmissionError(Exception):
    """Base error for execution admission."""


class AdmissionDeniedError(AdmissionError):
    """Fail-closed policy, ownership, placement, or containment denial at admission time."""


class AdmissionNotFoundError(AdmissionError):
    """Raised when an AdmissionRecord or target Program@rev cannot be found."""


class AdmissionConflictError(AdmissionError):
    """Raised on conflicting idempotency key or duplicate execution_id admission."""


class AdmissionValidationError(AdmissionError):
    """Raised when admission inputs or pinned manifests fail structural validation."""
