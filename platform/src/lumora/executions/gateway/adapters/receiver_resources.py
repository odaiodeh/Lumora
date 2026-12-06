"""Zero-Vault receiver resource, OAuth token, and egress-proxy host ports (DP9, S-05, S-06)."""

import base64
from collections.abc import Mapping
from uuid import UUID

from pydantic import JsonValue

from lumora.executions.gateway.adapters.http_client import GatewayHttpClient
from lumora.executions.gateway.models import EgressProxyRequest
from lumora.operations.taint import TaintRedactor
from lumora.resources.secrets import rehydrate_config
from lumora.resources.store import SavedResource
from lumora.sdk import HttpClientPool, HttpResponse, PrincipalMode

EGRESS_PROXY_HANDLE_PREFIX = "lumora-egress-proxy://"


class _RedeemedSecretLookup:
    """In-memory single-resource lookup adapter for rehydrate_config (zero vault master keys)."""

    def __init__(self, values: Mapping[str, str]) -> None:
        self._values = values

    def encrypt(self, plaintext: str) -> str:
        raise PermissionError("Zero-Vault receiver cannot encrypt secrets")

    def decrypt(self, ciphertext: str) -> str:
        return self._values[ciphertext]


class GatewayResourceStore:
    """Zero-Vault read-only ResourceStore fetching scoped resources & secrets via AttemptGateway."""

    def __init__(self, client: GatewayHttpClient, redactor: TaintRedactor) -> None:
        self._client = client
        self._redactor = redactor

    async def get(self, resource_id: UUID) -> SavedResource | None:
        view = await self._client.get_resource(resource_id)
        hydrated_cfg: dict[str, JsonValue] = dict(view.config)
        if view.secret_paths:
            redeemed_map: dict[str, str] = {}
            for path in view.secret_paths:
                redeemed = await self._client.redeem_secret(resource_id, path)
                self._redactor.register(redeemed.value)
                redeemed_map[path] = redeemed.value
            hydrated, _ = rehydrate_config(
                view.config,
                {p: p for p in redeemed_map},
                _RedeemedSecretLookup(redeemed_map),
            )
            hydrated_cfg = hydrated
        return SavedResource(
            resource_id=view.resource_id,
            owner_id=view.owner_id,
            type_key=view.type_key,
            name=view.name,
            version=view.version,
            config=hydrated_cfg,
            sealed_secrets={},
        )


class GatewayProxyConnectionTokenPort:
    """ConnectionTokenPort returning proxy handles in sandboxed mode or JIT tokens in trusted."""

    def __init__(
        self,
        client: GatewayHttpClient,
        redactor: TaintRedactor,
        *,
        grant_connection_by_resource: Mapping[UUID, UUID] | None = None,
        egress_proxy_required: bool | None = None,
    ) -> None:
        self._client = client
        self._redactor = redactor
        self._by_resource = dict(grant_connection_by_resource or {})
        self._proxy_required = (
            client.envelope.egress_proxy_required
            if egress_proxy_required is None
            else egress_proxy_required
        )

    async def get_bearer_token(
        self,
        *,
        provider_key: str,
        principal_mode: PrincipalMode,
        required_scopes: tuple[str, ...] = (),
        connection_id: UUID | None = None,
        resource_id: UUID | None = None,
    ) -> str:
        resolved_cid = connection_id or (
            self._by_resource.get(resource_id) if resource_id is not None else None
        )
        if resolved_cid is None:
            raise PermissionError(
                f"No pinned connection_id available for {provider_key!r} ({principal_mode.value})"
            )
        if self._proxy_required:
            return f"{EGRESS_PROXY_HANDLE_PREFIX}{resolved_cid}"
        minted = await self._client.mint_oauth_token(
            resolved_cid, required_scopes=required_scopes
        )
        self._redactor.register(minted.access_token)
        return minted.access_token


class GatewayEgressHttpClientPool:
    """HttpClientPool routing proxy-handle Bearer requests through Control-Plane EgressAuthProxy."""

    def __init__(
        self,
        gateway_client: GatewayHttpClient,
        *,
        direct_pool: HttpClientPool | None = None,
    ) -> None:
        self._gateway = gateway_client
        self._direct = direct_pool

    async def request(
        self,
        method: str,
        url: str,
        *,
        headers: Mapping[str, str] | None = None,
        params: Mapping[str, str] | None = None,
        json_body: JsonValue = None,
        content: bytes | None = None,
        timeout_seconds: float | None = None,
    ) -> HttpResponse:
        proxy_cid: UUID | None = None
        clean_headers: dict[str, str] = {}
        for k, v in (headers or {}).items():
            if k.lower() == "authorization" and v.startswith(
                f"Bearer {EGRESS_PROXY_HANDLE_PREFIX}"
            ):
                raw_cid = v.removeprefix(f"Bearer {EGRESS_PROXY_HANDLE_PREFIX}").strip()
                proxy_cid = UUID(raw_cid)
            else:
                clean_headers[k] = v

        if proxy_cid is not None:
            req = EgressProxyRequest(
                connection_id=proxy_cid,
                method=method.upper(),
                url=url,
                headers=clean_headers,
                params=dict(params) if params else {},
                json_body=json_body,
                body_b64=base64.b64encode(content).decode("ascii") if content is not None else None,
                timeout_seconds=timeout_seconds,
            )
            resp = await self._gateway.proxy_egress(req)
            body = base64.b64decode(resp.body_b64.encode("ascii")) if resp.body_b64 else b""
            return HttpResponse(status_code=resp.status_code, headers=resp.headers, body=body)

        if self._direct is None:
            raise PermissionError("Direct non-proxied HTTP egress is disabled in this receiver")
        return await self._direct.request(
            method,
            url,
            headers=headers,
            params=params,
            json_body=json_body,
            content=content,
            timeout_seconds=timeout_seconds,
        )
