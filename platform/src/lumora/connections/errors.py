"""Typed error hierarchy for lumora.connections (DP7a, ADR-0002 S-03/S-04)."""

from uuid import UUID


class ConnectionError(Exception):
    """Base error for OAuth App registry, My Connections, and CredentialBroker."""


class OAuthAppNotFoundError(ConnectionError):
    """Raised when no OAuth app is registered for a provider key."""


class ConnectionNotFoundError(ConnectionError):
    """Raised when a Connection record cannot be found."""


class ConnectionAccessError(ConnectionError):
    """Raised when a caller attempts to access or use another principal's Connection."""


class ConnectionValidationError(ConnectionError):
    """Raised when OAuth state, PKCE, callback, or connection configuration is invalid."""


class ConnectionScopeError(ConnectionError):
    """Raised when a Connection lacks one or more required OAuth scopes."""


class ConnectionGrantMismatchError(ConnectionError):
    """Raised when a Connection is revoked or its grant_version differs from AdmissionRecord."""


class ConnectionNeedsReauthError(ConnectionError):
    """Non-retryable error indicating user reauthorization is required (S-04)."""

    retryable: bool = False

    def __init__(self, connection_id: UUID, reason: str = "OAuth grant expired or revoked") -> None:
        self.connection_id = connection_id
        self.reason = reason
        super().__init__(f"Connection {connection_id} requires reauthorization: {reason}")


class ConnectionRefreshLockTimeoutError(ConnectionError):
    """Raised when waiting for a single-flight OAuth refresh lock times out."""


class RemoteConnectionPolicyDeniedError(ConnectionError):
    """Fail-closed M5 policy denial for remote Connection use until M6 Zero-Vault AttemptGateway."""


class OAuthInvalidGrantError(ConnectionError):
    """IdP returned OAuth 2.0 error=invalid_grant during token refresh."""


class OAuthProviderError(ConnectionError):
    """Transient or unexpected IdP token endpoint error."""

    def __init__(self, message: str, *, retryable: bool = True) -> None:
        self.retryable = retryable
        super().__init__(message)
