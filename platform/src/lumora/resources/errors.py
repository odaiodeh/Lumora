"""Domain errors and safe validation-error formatting for v4 Resources (DP3)."""

from pydantic import ValidationError


class ResourceDagError(Exception):
    """Base error for v4 Resource storage, DAG validation, construction, and probing."""


class ResourceNotFoundError(ResourceDagError):
    """Raised when a referenced Resource UUID does not exist."""


class ResourceAccessError(ResourceDagError):
    """Raised when a caller attempts to access or link another owner's Resource."""


class ResourcePortMismatchError(ResourceDagError):
    """Raised when a target Resource does not provide the required @port."""


class CyclicResourceError(ResourceDagError):
    """Raised when a Ref[Port] dependency graph contains a cycle."""


class ResourceVersionConflictError(ResourceDagError):
    """Raised on optimistic concurrency version mismatch during update/delete."""


class ResourceInUseError(ResourceDagError):
    """Raised when deleting a Resource still referenced by other saved Resources."""


class ResourceValidationError(ResourceDagError):
    """Raised when a Resource config fails schema or Ref validation."""


class ResourceProbeUnsupportedError(ResourceDagError):
    """Raised when probing a Resource type that does not implement .probe()."""


class DestinationDeniedError(ResourceDagError):
    """Raised when a network egress destination violates operator confinement policy."""


def format_validation_error(type_key: str, exc: ValidationError) -> str:
    """Format Pydantic ValidationError using ONLY safe field locations and codes."""
    parts: list[str] = []
    for err in exc.errors(include_url=False, include_context=False, include_input=False):
        code = str(err.get("type", "validation_error"))
        raw_loc = tuple(err.get("loc", ()))
        if code == "extra_forbidden" and raw_loc:
            parent = ".".join(str(segment) for segment in raw_loc[:-1])
            loc = f"{parent}.<unknown_field>" if parent else "<unknown_field>"
        else:
            loc = ".".join(str(segment) for segment in raw_loc) or "<root>"
        parts.append(f"{loc} [{code}]")
    summary = "; ".join(parts) if parts else "schema validation failed"
    return f"Invalid config for {type_key!r}: {summary}"
