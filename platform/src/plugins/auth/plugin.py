"""Pure lumora.sdk Auth Connector @resource_type implementations (HttpAuth, BearerAuth)."""

from collections.abc import Mapping
from posixpath import normpath
from typing import Literal
from urllib.parse import unquote, urlparse
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, JsonValue, SecretStr, model_validator

from lumora.sdk import (
    BearerAuth,
    ConnectionTokenPort,
    HttpAuth,
    Plugin,
    PrincipalMode,
    ProbeResult,
    ProbeStatus,
    resource_type,
)


def _validate_header_name(name: str) -> None:
    if not name.strip() or "\r" in name or "\n" in name or ":" in name:
        raise ValueError("Header names must be non-empty valid HTTP header tokens")


def _validate_header_value(value: str) -> None:
    if not value.strip() or "\r" in value or "\n" in value:
        raise ValueError("Header values must be non-empty single-line strings")


class StaticHeaderAuthConfig(BaseModel):
    """Static HTTP header authentication connector (OWNER principal only)."""

    model_config = ConfigDict(extra="forbid")
    principal_mode: PrincipalMode = PrincipalMode.OWNER
    headers: dict[str, SecretStr] = Field(min_length=1)

    @model_validator(mode="after")
    def _validate_headers(self) -> StaticHeaderAuthConfig:
        if self.principal_mode is not PrincipalMode.OWNER:
            raise ValueError(
                "Static header credentials only support PrincipalMode.OWNER; "
                "use a Connection/OAuth connector for CALLER credentials"
            )
        for name, secret in self.headers.items():
            _validate_header_name(name)
            _validate_header_value(secret.get_secret_value())
        return self


class _StaticHeaderAuthClient:
    def __init__(self, headers: Mapping[str, str]) -> None:
        self._headers = dict(headers)

    async def headers(self, *, method: str = "GET", url: str = "") -> Mapping[str, str]:
        return dict(self._headers)


@resource_type(
    "auth.static_headers@1",
    provides=HttpAuth,
    config=StaticHeaderAuthConfig,
    title="Static HTTP Header Auth",
)
class StaticHeaderAuthResource:
    """Provides HttpAuth from configured secret headers."""

    @staticmethod
    async def build(cfg: StaticHeaderAuthConfig) -> HttpAuth:
        return _StaticHeaderAuthClient({k: v.get_secret_value() for k, v in cfg.headers.items()})

    @staticmethod
    async def probe(cfg: StaticHeaderAuthConfig) -> ProbeResult:
        header_names: list[JsonValue] = list(sorted(cfg.headers.keys()))
        return ProbeResult(
            status=ProbeStatus.OK,
            message=f"Configured {len(cfg.headers)} authentication header(s)",
            details={"header_names": header_names},
        )


class StaticBearerAuthConfig(BaseModel):
    """Static Bearer token authentication connector (OWNER principal only)."""

    model_config = ConfigDict(extra="forbid")
    principal_mode: PrincipalMode = PrincipalMode.OWNER
    token: SecretStr
    scheme: str = Field(default="Bearer", min_length=1)
    extra_headers: dict[str, SecretStr] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _validate_token(self) -> StaticBearerAuthConfig:
        if self.principal_mode is not PrincipalMode.OWNER:
            raise ValueError(
                "Static bearer credentials only support PrincipalMode.OWNER; "
                "use a Connection/OAuth connector for CALLER credentials"
            )
        _validate_header_value(self.token.get_secret_value())
        if "\r" in self.scheme or "\n" in self.scheme or not self.scheme.strip():
            raise ValueError("Authorization scheme must be a non-empty single-line token")
        for name, secret in self.extra_headers.items():
            _validate_header_name(name)
            _validate_header_value(secret.get_secret_value())
        return self


class _StaticBearerAuthClient:
    def __init__(self, token: str, scheme: str, extra_headers: Mapping[str, str]) -> None:
        self._token = token
        self._scheme = scheme
        self._extra_headers = dict(extra_headers)

    async def bearer_token(self) -> str:
        return self._token

    async def headers(self, *, method: str = "GET", url: str = "") -> Mapping[str, str]:
        out = dict(self._extra_headers)
        out["Authorization"] = f"{self._scheme} {self._token}"
        return out


@resource_type(
    "auth.static_bearer@1",
    provides=BearerAuth,
    config=StaticBearerAuthConfig,
    title="Static Bearer Auth",
)
class StaticBearerAuthResource:
    """Provides BearerAuth (and nominally HttpAuth) from a configured secret token."""

    @staticmethod
    async def build(cfg: StaticBearerAuthConfig) -> BearerAuth:
        return _StaticBearerAuthClient(
            token=cfg.token.get_secret_value(),
            scheme=cfg.scheme,
            extra_headers={k: v.get_secret_value() for k, v in cfg.extra_headers.items()},
        )

    @staticmethod
    async def probe(cfg: StaticBearerAuthConfig) -> ProbeResult:
        return ProbeResult(
            status=ProbeStatus.OK,
            message="Bearer credentials configured",
            details={"scheme": cfg.scheme, "principal_mode": cfg.principal_mode.value},
        )


class JiraOAuthConfig(BaseModel):
    """Atlassian Jira 3LO OAuth 2.0 Auth Connector (OWNER or CALLER principal; S-03, S-04)."""

    model_config = ConfigDict(extra="forbid")
    provider_key: Literal["jira"] = "jira"
    principal_mode: PrincipalMode = PrincipalMode.OWNER
    required_scopes: tuple[str, ...] = ("read:jira-work",)
    connection_id: UUID | None = None
    cloud_id: str | None = Field(default=None, min_length=1)

    @model_validator(mode="after")
    def _validate_jira_oauth(self) -> JiraOAuthConfig:
        if not self.required_scopes or any(not s.strip() for s in self.required_scopes):
            raise ValueError("JiraOAuthConfig.required_scopes must contain non-empty OAuth scopes")
        if self.principal_mode is PrincipalMode.CALLER and self.connection_id is not None:
            raise ValueError(
                "JiraOAuthConfig cannot pin connection_id when principal_mode is CALLER"
            )
        return self


_JIRA_ALLOWED_HOST = "api.atlassian.com"


def _validate_jira_request_url(url: str, *, cloud_id: str | None) -> None:
    """Fail closed if a caller attempts to send Jira OAuth credentials to an unrelated origin."""
    parsed = urlparse(url)
    if (
        parsed.scheme != "https"
        or parsed.username is not None
        or parsed.password is not None
        or (parsed.hostname or "").lower() != _JIRA_ALLOWED_HOST
        or (parsed.port is not None and parsed.port != 443)
    ):
        raise PermissionError(
            "Jira 3LO credentials may only be sent to https://api.atlassian.com"
        )
    raw_path = parsed.path or ""
    decoded_path = unquote(raw_path)
    if (
        "\\" in raw_path
        or "\\" in decoded_path
        or any(seg in (".", "..") for seg in raw_path.split("/"))
        or any(seg in (".", "..") for seg in decoded_path.split("/"))
    ):
        raise PermissionError("Jira 3LO request URL path must be canonical (no dot segments)")
    canonical = normpath(decoded_path) if decoded_path else "/"
    if cloud_id is not None:
        prefix = f"/ex/jira/{cloud_id}"
        if canonical != prefix and not canonical.startswith(prefix + "/"):
            raise PermissionError(
                f"Jira 3LO credentials are scoped to cloud_id {cloud_id!r}"
            )


class _JiraOAuthBearerClient:
    def __init__(self, cfg: JiraOAuthConfig, tokens: ConnectionTokenPort) -> None:
        self._cfg = cfg
        self._tokens = tokens

    async def bearer_token(self) -> str:
        return await self._tokens.get_bearer_token(
            provider_key=self._cfg.provider_key,
            principal_mode=self._cfg.principal_mode,
            required_scopes=self._cfg.required_scopes,
            connection_id=self._cfg.connection_id,
        )

    async def headers(self, *, method: str = "GET", url: str = "") -> Mapping[str, str]:
        _validate_jira_request_url(url, cloud_id=self._cfg.cloud_id)
        token = await self.bearer_token()
        return {
            "Authorization": f"Bearer {token}",
            "Accept": "application/json",
        }


@resource_type(
    "auth.jira_oauth@1",
    provides=BearerAuth,
    config=JiraOAuthConfig,
    host_ports=(ConnectionTokenPort,),
    title="Jira 3LO OAuth Auth",
)
class JiraOAuthAuthResource:
    """Provides BearerAuth (and HttpAuth) via Control-Plane Jira 3LO My Connections (S-03, S-04)."""

    @staticmethod
    async def build(
        cfg: JiraOAuthConfig,
        *,
        connection_tokens: ConnectionTokenPort,
    ) -> BearerAuth:
        return _JiraOAuthBearerClient(cfg, connection_tokens)

    @staticmethod
    async def probe(
        cfg: JiraOAuthConfig,
        *,
        connection_tokens: ConnectionTokenPort,
    ) -> ProbeResult:
        await connection_tokens.get_bearer_token(
            provider_key=cfg.provider_key,
            principal_mode=cfg.principal_mode,
            required_scopes=cfg.required_scopes,
            connection_id=cfg.connection_id,
        )
        scopes: list[JsonValue] = list(cfg.required_scopes)
        return ProbeResult(
            status=ProbeStatus.OK,
            message="Jira 3LO OAuth connection verified",
            details={
                "provider_key": cfg.provider_key,
                "principal_mode": cfg.principal_mode.value,
                "required_scopes": scopes,
                "cloud_id": cfg.cloud_id,
            },
        )


PLUGIN = Plugin(
    key="lumora.auth",
    version="1.0.0",
    resources=(StaticHeaderAuthResource, StaticBearerAuthResource, JiraOAuthAuthResource),
)
