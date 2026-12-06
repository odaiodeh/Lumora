"""Control-Plane Egress Auth Proxy injecting OAuth Bearer headers strictly on the wire (S-04)."""

import base64
from collections.abc import Awaitable, Callable, Collection, Mapping
from posixpath import normpath
from urllib.parse import unquote, urlparse
from uuid import UUID

from pydantic import Field, JsonValue

from lumora.admissions.models import AdmissionRecord
from lumora.connections.broker import CredentialBroker
from lumora.connections.models import PinnedConnectionGrant
from lumora.executions.gateway.errors import (
    GatewayAccessDeniedError,
    GatewayPolicyDeniedError,
    GatewayValidationError,
)
from lumora.executions.gateway.models import EgressProxyRequest, EgressProxyResponse
from lumora.operations.taint import TaintRedactor
from lumora.resources.store import ResourceStore
from lumora.sdk import HttpClientPool, SdkModel

_STRIPPED_REQUEST_HEADERS = frozenset({"authorization", "proxy-authorization", "cookie", "host"})
_STRIPPED_RESPONSE_HEADERS = frozenset({"set-cookie", "authorization", "proxy-authorization"})
_ALLOWED_METHODS = frozenset({"GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"})


class ProviderEgressAudience(SdkModel):
    """Operator-approved destination audience permitted to receive a provider's OAuth Bearer."""

    provider_key: str = Field(min_length=1)
    allowed_hosts: tuple[str, ...] = Field(min_length=1)
    allowed_schemes: tuple[str, ...] = ("https",)
    required_path_prefix: str | None = None


def default_provider_audiences() -> dict[str, ProviderEgressAudience]:
    """Built-in vetted OAuth provider audiences (unknown providers fail closed)."""
    return {
        "jira": ProviderEgressAudience(
            provider_key="jira",
            allowed_hosts=("api.atlassian.com",),
            allowed_schemes=("https",),
        )
    }


def _validate_provider_origin(
    provider_key: str,
    url: str,
    resource_config: Mapping[str, JsonValue],
    audiences: Mapping[str, ProviderEgressAudience],
) -> None:
    """Enforce operator-approved provider audience & path constraints fail-closed before minting."""
    audience = audiences.get(provider_key)
    if audience is None:
        raise GatewayPolicyDeniedError(
            f"No operator-approved egress audience configured for provider {provider_key!r} (S-04)"
        )
    parsed = urlparse(url)
    scheme = parsed.scheme.lower()
    host = (parsed.hostname or "").lower().rstrip(".")
    if scheme not in {s.lower() for s in audience.allowed_schemes} or not host:
        raise GatewayPolicyDeniedError(
            f"Egress proxy target scheme/host denied for provider {provider_key!r}"
        )
    if parsed.username is not None or parsed.password is not None:
        raise GatewayPolicyDeniedError("Egress proxy target URL must not contain userinfo")
    allowed_hosts = {h.lower().rstrip(".") for h in audience.allowed_hosts}
    if host not in allowed_hosts:
        raise GatewayPolicyDeniedError(
            f"Host {host!r} is not an approved audience for provider {provider_key!r}"
        )
    if scheme == "https" and parsed.port is not None and parsed.port != 443:
        raise GatewayPolicyDeniedError(
            f"Non-standard HTTPS port {parsed.port} denied for provider {provider_key!r}"
        )
    raw_path = parsed.path or ""
    decoded = unquote(raw_path)
    if (
        "\\" in raw_path
        or "\\" in decoded
        or any(seg in (".", "..") for seg in raw_path.split("/"))
        or any(seg in (".", "..") for seg in decoded.split("/"))
    ):
        raise GatewayPolicyDeniedError("Egress proxy target path must be canonical")
    canonical = normpath(decoded) if decoded else "/"

    if audience.required_path_prefix is not None:
        prefix = audience.required_path_prefix.rstrip("/")
        if canonical != prefix and not canonical.startswith(prefix + "/"):
            raise GatewayPolicyDeniedError(
                f"Path {canonical!r} outside required audience prefix {prefix!r}"
            )

    if provider_key == "jira":
        cloud_id = resource_config.get("cloud_id")
        if isinstance(cloud_id, str) and cloud_id:
            prefix = f"/ex/jira/{cloud_id}"
            if canonical != prefix and not canonical.startswith(prefix + "/"):
                raise GatewayPolicyDeniedError(
                    f"Jira OAuth egress proxy is scoped to cloud_id {cloud_id!r}"
                )


def _scrub_response_bytes(body: bytes, redactor: TaintRedactor) -> bytes:
    if not body or redactor.secret_count == 0:
        return body
    try:
        decoded = body.decode("utf-8")
        return redactor.redact_text(decoded).encode("utf-8")
    except UnicodeDecodeError:
        latin = body.decode("latin-1")
        return redactor.redact_text(latin).encode("latin-1")


class EgressAuthProxy:
    """Injects Control-Plane OAuth Bearer tokens on the wire so workers never see raw tokens."""

    def __init__(
        self,
        *,
        credential_broker: CredentialBroker,
        http_pool: HttpClientPool,
        resource_store: ResourceStore,
        provider_audiences: Mapping[str, ProviderEgressAudience] | None = None,
    ) -> None:
        self._broker = credential_broker
        self._http_pool = http_pool
        self._resources = resource_store
        merged = default_provider_audiences()
        if provider_audiences is not None:
            merged.update(provider_audiences)
        self._audiences = merged

    def _resolve_pinned_grant(
        self,
        record: AdmissionRecord,
        request: EgressProxyRequest,
        *,
        grant_versions: Mapping[str, int],
        allowed_resource_ids: Collection[UUID],
    ) -> PinnedConnectionGrant:
        cid_str = str(request.connection_id)
        pinned_gv = grant_versions.get(cid_str)
        if pinned_gv is None:
            raise GatewayAccessDeniedError(
                f"Connection {request.connection_id} is not authorized for this attempt"
            )
        allowed = set(allowed_resource_ids)
        matches = [
            g
            for g in record.grants
            if g.connection_id == request.connection_id and g.resource_id in allowed
        ]
        if not matches:
            raise GatewayAccessDeniedError(
                f"Connection {request.connection_id} has no authorized resource in this attempt"
            )
        if len(matches) > 1:
            raise GatewayAccessDeniedError(
                f"Ambiguous multiple resources bound to connection {request.connection_id}"
            )
        grant = matches[0]
        if grant.grant_version != pinned_gv:
            raise GatewayAccessDeniedError(
                f"Grant version mismatch for connection {request.connection_id}"
            )
        return grant

    async def forward(
        self,
        request: EgressProxyRequest,
        *,
        record: AdmissionRecord,
        grant_versions: Mapping[str, int],
        allowed_resource_ids: Collection[UUID],
        redactor: TaintRedactor,
        on_taint_secret: Callable[[str], Awaitable[None]] | None = None,
    ) -> EgressProxyResponse:
        """Verify provider audience fail-closed, mint JIT token in CP, inject Bearer & scrub."""
        method = request.method.upper()
        if method not in _ALLOWED_METHODS:
            raise GatewayValidationError(f"Unsupported HTTP method {request.method!r}")
        if request.json_body is not None and request.body_b64 is not None:
            raise GatewayValidationError("Specify at most one of json_body or body_b64")

        grant = self._resolve_pinned_grant(
            record,
            request,
            grant_versions=grant_versions,
            allowed_resource_ids=allowed_resource_ids,
        )
        saved_res = await self._resources.get(grant.resource_id)
        if saved_res is None or saved_res.owner_id != record.program_owner_id:
            raise GatewayAccessDeniedError(
                f"Pinned Auth Resource {grant.resource_id} is missing or inaccessible"
            )
        _validate_provider_origin(
            grant.provider_key, request.url, saved_res.config, self._audiences
        )

        minted = await self._broker.mint_access_token(
            grant.connection_id,
            expected_grant_version=grant.grant_version,
            owner_id=grant.principal_id,
            tenant_id=record.tenant_id,
            required_scopes=grant.scopes,
            remote_execution=False,
        )
        raw_token = minted.access_token.get_secret_value()
        redactor.register(raw_token)
        if on_taint_secret is not None:
            await on_taint_secret(raw_token)

        outbound_headers: dict[str, str] = {
            k: v
            for k, v in request.headers.items()
            if k.lower() not in _STRIPPED_REQUEST_HEADERS
        }
        outbound_headers["Authorization"] = f"Bearer {raw_token}"

        raw_content: bytes | None = None
        if request.body_b64 is not None:
            try:
                raw_content = base64.b64decode(request.body_b64.encode("ascii"), validate=True)
            except ValueError as exc:
                raise GatewayValidationError("Invalid base64 body_b64 payload") from exc

        resp = await self._http_pool.request(
            method,
            request.url,
            headers=outbound_headers,
            params=request.params or None,
            json_body=request.json_body,
            content=raw_content,
            timeout_seconds=request.timeout_seconds,
        )
        clean_headers = {
            redactor.redact_text(k): redactor.redact_text(v)
            for k, v in resp.headers.items()
            if k.lower() not in _STRIPPED_RESPONSE_HEADERS
        }
        clean_body = _scrub_response_bytes(resp.body, redactor)
        return EgressProxyResponse(
            status_code=resp.status_code,
            headers=clean_headers,
            body_b64=base64.b64encode(clean_body).decode("ascii") if clean_body else "",
        )
