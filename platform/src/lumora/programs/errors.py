"""Errors for Lumora v4 Programs, lumora.graph@1, composition, and RevisionManifests (DP5-DP6)."""

from pydantic import ValidationError


class ProgramError(Exception):
    """Base error for Lumora v4 Programs."""


class ProgramValidationError(ProgramError):
    """Raised when a Program definition, Slot binding, or input fails validation."""


class GraphValidationError(ProgramValidationError):
    """Raised when a lumora.graph@1 definition fails static validation."""


class IrreducibleLoopError(GraphValidationError):
    """Raised when a lumora.graph@1 graph contains an irreducible (multi-entry) loop (K-05)."""


class UnresolvedJoinError(ProgramError):
    """Raised when JoinPolicy.ACTIVE detects a stalled frontier with unresolved joins (K-05)."""


class ProgramNotFoundError(ProgramError):
    """Raised when a Program ID does not exist."""


class ProgramAccessError(ProgramError):
    """Raised when a caller attempts to access another owner's Program."""


class ProgramVersionConflictError(ProgramError):
    """Raised on optimistic concurrency conflict updating a Program draft."""


class RevisionNotFoundError(ProgramError):
    """Raised when a requested Program@rev revision does not exist."""


class RevisionDriftError(ProgramError):
    """Raised when a RevisionManifest has incompatible drift or secret leakage."""


class ProgramExecutionError(ProgramError):
    """Raised when a Program execution fails at runtime."""


def format_validation_error(exc: ValidationError) -> str:
    """Format a Pydantic ValidationError without echoing raw input values (secret-safe)."""
    parts: list[str] = []
    for err in exc.errors(include_url=False, include_input=False):
        loc = ".".join(str(seg) for seg in err.get("loc", ())) or "<root>"
        err_type = err.get("type", "validation_error")
        msg = err.get("msg", "invalid value")
        parts.append(f"{loc}: {msg} ({err_type})")
    return "; ".join(parts) if parts else "validation failed"
