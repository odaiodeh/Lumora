"""Auth connector @port declarations (HttpAuth, BearerAuth) and PrincipalMode (S-03)."""

from collections.abc import Mapping
from enum import StrEnum
from typing import Protocol
from uuid import UUID

from pydantic import model_validator

from lumora.sdk.keys import SdkModel, validate_identifier
from lumora.sdk.ports import HostLifetime, host_port, port


class PrincipalMode(StrEnum):
    """Which principal's Connection grant authorizes an Auth Connector (S-03)."""

    OWNER = "owner"
    CALLER = "caller"


@port("lumora.http_auth@1", group="auth", title="HTTP Auth")
class HttpAuth(Protocol):
    """In-process @port supplying request authentication headers."""

    async def headers(self, *, method: str = "GET", url: str = "") -> Mapping[str, str]: ...


@port("lumora.bearer_auth@1", group="auth", extends=HttpAuth, title="Bearer Auth")
class BearerAuth(HttpAuth, Protocol):
    """In-process @port supplying a Bearer access token and Authorization header."""

    async def bearer_token(self) -> str: ...


class ConnectionRequirement(SdkModel):
    """Declarative OAuth/Connection requirement surfaced by an Auth Connector Resource."""

    provider_key: str
    principal_mode: PrincipalMode
    required_scopes: tuple[str, ...] = ()

    @model_validator(mode="after")
    def _validate_requirement(self) -> ConnectionRequirement:
        validate_identifier(self.provider_key, kind="connection provider")
        if any(not scope.strip() for scope in self.required_scopes):
            raise ValueError("ConnectionRequirement.required_scopes entries must be non-empty")
        return self


@host_port(
    "lumora.host.connection_tokens@1",
    lifetime=HostLifetime.ATTEMPT,
    title="Connection Tokens",
)
class ConnectionTokenPort(Protocol):
    """Attempt-scoped @host_port minting JIT OAuth access tokens for Auth Connectors (S-03)."""

    async def get_bearer_token(
        self,
        *,
        provider_key: str,
        principal_mode: PrincipalMode,
        required_scopes: tuple[str, ...] = (),
        connection_id: UUID | None = None,
        resource_id: UUID | None = None,
    ) -> str: ...
