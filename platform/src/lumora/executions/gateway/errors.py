"""Typed fail-closed errors for DP9 AttemptToken and AttemptGateway (S-05, S-06)."""


class GatewayError(Exception):
    """Base error for DP9 AttemptGateway operations."""


class AttemptTokenError(GatewayError):
    """Raised when an AttemptToken is missing, malformed, forged, expired, or revoked."""


class GatewayAccessDeniedError(GatewayError):
    """Raised when a valid AttemptToken attempts an out-of-scope or cross-root operation."""


class GatewayPolicyDeniedError(GatewayError):
    """Raised when AttemptGateway policy denies an operation (e.g. raw OAuth in sandbox)."""


class GatewayConflictError(GatewayError):
    """Raised on duplicate or stale approval/grant state inside AttemptGateway."""


class GatewayValidationError(GatewayError):
    """Raised on malformed gateway requests or envelope decoding failures."""
