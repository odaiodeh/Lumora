"""Pure lumora.sdk Auth Connector @resource_type implementations (HttpAuth, BearerAuth)."""

from collections.abc import Mapping

from pydantic import BaseModel, ConfigDict, Field, JsonValue, SecretStr, model_validator

from lumora.sdk import (
    BearerAuth,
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


V4_PLUGIN = Plugin(
    key="lumora.auth",
    version="1.0.0",
    resources=(StaticHeaderAuthResource, StaticBearerAuthResource),
)
