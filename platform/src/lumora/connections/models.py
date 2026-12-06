"""Pydantic wire, storage, and public-view models for My Connections & OAuth 3LO (S-03, S-04)."""

from enum import StrEnum
from urllib.parse import urlparse
from uuid import UUID

from pydantic import Field, JsonValue, SecretStr, model_validator

from lumora.sdk import PrincipalMode, SdkModel, validate_identifier


def _validate_https_url(url: str, *, label: str) -> str:
    parsed = urlparse(url)
    if parsed.scheme not in ("https", "http") or not parsed.netloc:
        raise ValueError(f"{label} must be a valid HTTP(S) URL")
    if parsed.scheme != "https" and parsed.hostname not in ("localhost", "127.0.0.1"):
        raise ValueError(f"{label} must use https:// outside localhost")
    return url


def _normalize_scopes(scopes: tuple[str, ...]) -> tuple[str, ...]:
    cleaned = tuple(dict.fromkeys(s.strip() for s in scopes if s.strip()))
    if len(cleaned) != len(scopes):
        raise ValueError("OAuth scopes must be non-empty unique strings")
    return cleaned


class ConnectionStatus(StrEnum):
    """Lifecycle status of a user or service principal's OAuth Connection."""

    ACTIVE = "active"
    NEEDS_REAUTH = "needs_reauth"
    REVOKED = "revoked"


class OAuthAppConfig(SdkModel):
    """Control-Plane OAuth 2.0 client registration (client_secret never leaves CP; S-04)."""

    provider_key: str = Field(min_length=1)
    display_name: str = Field(min_length=1)
    authorize_url: str = Field(min_length=1)
    token_url: str = Field(min_length=1)
    client_id: str = Field(min_length=1)
    client_secret: SecretStr
    redirect_uri: str = Field(min_length=1)
    default_scopes: tuple[str, ...] = ()
    extra_authorize_params: dict[str, str] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _validate_app(self) -> OAuthAppConfig:
        validate_identifier(self.provider_key, kind="oauth provider")
        _validate_https_url(self.authorize_url, label="authorize_url")
        _validate_https_url(self.token_url, label="token_url")
        _validate_https_url(self.redirect_uri, label="redirect_uri")
        if not self.client_secret.get_secret_value().strip():
            raise ValueError("client_secret must be non-empty")
        _normalize_scopes(self.default_scopes)
        return self


class OAuthAppPublicView(SdkModel):
    """Secret-free public projection of a registered OAuth App."""

    provider_key: str
    display_name: str
    authorize_url: str
    redirect_uri: str
    default_scopes: tuple[str, ...] = ()


class StoredOAuthApp(SdkModel):
    """Persisted OAuth App record storing only encrypted client_secret ciphertext."""

    provider_key: str = Field(min_length=1)
    display_name: str = Field(min_length=1)
    authorize_url: str = Field(min_length=1)
    token_url: str = Field(min_length=1)
    client_id: str = Field(min_length=1)
    sealed_client_secret: str = Field(min_length=1, repr=False)
    redirect_uri: str = Field(min_length=1)
    default_scopes: tuple[str, ...] = ()
    extra_authorize_params: dict[str, str] = Field(default_factory=dict)

    def to_public_view(self) -> OAuthAppPublicView:
        return OAuthAppPublicView(
            provider_key=self.provider_key,
            display_name=self.display_name,
            authorize_url=self.authorize_url,
            redirect_uri=self.redirect_uri,
            default_scopes=self.default_scopes,
        )


class OAuthStateRecord(SdkModel):
    """Short-lived single-use CSRF state + sealed PKCE verifier for 3LO authorization."""

    state: str = Field(min_length=16)
    tenant_id: str = Field(min_length=1)
    owner_id: str = Field(min_length=1)
    provider_key: str = Field(min_length=1)
    display_name: str = Field(min_length=1)
    requested_scopes: tuple[str, ...] = ()
    sealed_code_verifier: str = Field(min_length=1, repr=False)
    reauthorize_connection_id: UUID | None = None
    expected_grant_version: int | None = Field(default=None, strict=True, ge=1)
    expires_at_epoch_ms: int = Field(strict=True, ge=0)


class OAuthAuthorizationStart(SdkModel):
    """Returned to the caller/UI to redirect the user to the OAuth IdP consent screen."""

    provider_key: str
    authorize_url: str
    state: str
    expires_at_epoch_ms: int = Field(strict=True, ge=0)


class OAuthTokenResponse(SdkModel):
    """Validated token response from an OAuth 2.0 IdP token endpoint."""

    access_token: SecretStr
    refresh_token: SecretStr | None = None
    expires_in: int = Field(strict=True, ge=1)
    scope: str = ""
    token_type: str = Field(default="Bearer")
    metadata: dict[str, JsonValue] = Field(default_factory=dict)


class PendingRefreshIntent(SdkModel):
    """Pre-IdP refresh intent with monotonic fencing token for CAS rotation safety (S-04)."""

    fencing_token: int = Field(strict=True, ge=1)
    expected_grant_version: int = Field(strict=True, ge=1)
    expected_rotation_generation: int = Field(strict=True, ge=0)
    started_at_epoch_ms: int = Field(strict=True, ge=0)
    expires_at_epoch_ms: int = Field(strict=True, ge=0)


class StoredConnection(SdkModel):
    """Control-Plane persisted Connection; refresh_token is encrypted at rest and never exported."""

    connection_id: UUID
    tenant_id: str = Field(min_length=1)
    owner_id: str = Field(min_length=1)
    provider_key: str = Field(min_length=1)
    display_name: str = Field(min_length=1)
    status: ConnectionStatus = ConnectionStatus.ACTIVE
    scopes: tuple[str, ...] = ()
    grant_version: int = Field(default=1, strict=True, ge=1)
    rotation_generation: int = Field(default=0, strict=True, ge=0)
    fencing_token: int = Field(default=0, strict=True, ge=0)
    sealed_access_token: str = Field(default="", repr=False)
    sealed_refresh_token: str = Field(default="", repr=False)
    access_token_expires_at_epoch_ms: int = Field(default=0, strict=True, ge=0)
    pending_refresh: PendingRefreshIntent | None = None
    metadata: dict[str, JsonValue] = Field(default_factory=dict)
    created_at_epoch_ms: int = Field(strict=True, ge=0)
    updated_at_epoch_ms: int = Field(strict=True, ge=0)
    revoked_at_epoch_ms: int | None = Field(default=None, strict=True, ge=0)
    reauth_reason: str | None = None

    def to_public_view(self) -> ConnectionPublicView:
        return ConnectionPublicView(
            connection_id=self.connection_id,
            tenant_id=self.tenant_id,
            owner_id=self.owner_id,
            provider_key=self.provider_key,
            display_name=self.display_name,
            status=self.status,
            scopes=self.scopes,
            grant_version=self.grant_version,
            rotation_generation=self.rotation_generation,
            access_token_expires_at_epoch_ms=self.access_token_expires_at_epoch_ms,
            metadata=dict(self.metadata),
            created_at_epoch_ms=self.created_at_epoch_ms,
            updated_at_epoch_ms=self.updated_at_epoch_ms,
            reauth_reason=self.reauth_reason,
        )


class ConnectionPublicView(SdkModel):
    """100% secret-free API projection of a saved My Connection record."""

    connection_id: UUID
    tenant_id: str
    owner_id: str
    provider_key: str
    display_name: str
    status: ConnectionStatus
    scopes: tuple[str, ...] = ()
    grant_version: int = Field(strict=True, ge=1)
    rotation_generation: int = Field(strict=True, ge=0)
    access_token_expires_at_epoch_ms: int = Field(strict=True, ge=0)
    metadata: dict[str, JsonValue] = Field(default_factory=dict)
    created_at_epoch_ms: int = Field(strict=True, ge=0)
    updated_at_epoch_ms: int = Field(strict=True, ge=0)
    reauth_reason: str | None = None


class PinnedConnectionGrant(SdkModel):
    """Immutable grant pin frozen into AdmissionRecord.grants at AdmitExecution (K-08, S-03)."""

    resource_id: UUID
    provider_key: str = Field(min_length=1)
    principal_mode: PrincipalMode
    principal_id: str = Field(min_length=1)
    connection_id: UUID
    grant_version: int = Field(strict=True, ge=1)
    scopes: tuple[str, ...] = ()


class MintedAccessToken(SdkModel):
    """Short-lived JIT OAuth access token minted by Control-Plane CredentialBroker (S-04)."""

    connection_id: UUID
    grant_version: int = Field(strict=True, ge=1)
    rotation_generation: int = Field(strict=True, ge=0)
    access_token: SecretStr
    expires_at_epoch_ms: int = Field(strict=True, ge=0)
    scopes: tuple[str, ...] = ()
