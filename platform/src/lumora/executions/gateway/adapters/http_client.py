"""Zero-Vault HTTP transport client for /internal/attempt-gateway/* (DP9, S-05)."""

import base64
import secrets
from collections.abc import Mapping
from typing import Any
from uuid import UUID

import httpx

from lumora.executions.gateway.control import ControlPollResponse
from lumora.executions.gateway.errors import GatewayError
from lumora.executions.gateway.models import (
    ApprovalSubmissionResponse,
    AttemptSessionInfo,
    BudgetTopupRequest,
    BudgetTopupResponse,
    BudgetUsageRequest,
    BudgetUsageResponse,
    EgressProxyRequest,
    EgressProxyResponse,
    EmitEventsRequest,
    GatewayEventItem,
    GatewayResourceView,
    GetBlobRequest,
    GetBlobResponse,
    MintOAuthTokenRequest,
    MintOAuthTokenResponse,
    PutBlobRequest,
    PutBlobResponse,
    RedeemSecretRequest,
    RedeemSecretResponse,
    RequestApprovalHttp,
    WorkflowCredentialRequest,
    WorkflowCredentialResponse,
)
from lumora.executions.gateway.tokens import AttemptEnvelopePayload
from lumora.sdk import ApprovalRequest, BudgetReport


class GatewayHttpClient:
    """HTTP client communicating exclusively with /internal/attempt-gateway/* via AttemptToken."""

    def __init__(
        self,
        envelope: AttemptEnvelopePayload,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        timeout_seconds: float = 30.0,
    ) -> None:
        self._envelope = envelope
        token = envelope.attempt_token.get_secret_value()
        self._client = httpx.AsyncClient(
            base_url=envelope.gateway_url.rstrip("/"),
            headers={"Authorization": f"Bearer {token}"},
            timeout=timeout_seconds,
            limits=httpx.Limits(max_keepalive_connections=0),
            transport=transport,
            follow_redirects=False,
        )

    @property
    def envelope(self) -> AttemptEnvelopePayload:
        return self._envelope

    async def aclose(self) -> None:
        await self._client.aclose()

    async def __aenter__(self) -> GatewayHttpClient:
        return self

    async def __aexit__(self, exc_type: object, exc: object, tb: object) -> None:
        await self.aclose()

    async def _request_json(
        self,
        method: str,
        path: str,
        *,
        json_body: Any = None,
        params: Mapping[str, Any] | None = None,
    ) -> Any:
        try:
            resp = await self._client.request(method, path, json=json_body, params=params)
        except httpx.HTTPError as exc:
            detail = f"{type(exc).__name__}: {exc}" if str(exc) else type(exc).__name__
            raise GatewayError(
                f"AttemptGateway transport failure on {method} {path}: {detail}"
            ) from exc
        if resp.status_code >= 400:
            detail = resp.text
            try:
                body = resp.json()
                if isinstance(body, dict) and "detail" in body:
                    detail = str(body["detail"])
            except ValueError:
                pass
            raise GatewayError(
                f"AttemptGateway {method} {path} failed ({resp.status_code}): {detail}"
            )
        return resp.json()

    async def verify_session(self) -> AttemptSessionInfo:
        """Authenticate active attempt and fetch authoritative placement, deadline, and budget."""
        data = await self._request_json("GET", "/internal/attempt-gateway/session")
        return AttemptSessionInfo.model_validate(data)

    async def get_resource(self, resource_id: UUID) -> GatewayResourceView:
        data = await self._request_json("GET", f"/internal/attempt-gateway/resources/{resource_id}")
        return GatewayResourceView.model_validate(data)

    async def redeem_secret(self, resource_id: UUID, field: str) -> RedeemSecretResponse:
        req = RedeemSecretRequest(resource_id=resource_id, field=field)
        data = await self._request_json(
            "POST", "/internal/attempt-gateway/secrets", json_body=req.model_dump(mode="json")
        )
        return RedeemSecretResponse.model_validate(data)

    async def mint_oauth_token(
        self, connection_id: UUID, *, required_scopes: tuple[str, ...] = ()
    ) -> MintOAuthTokenResponse:
        req = MintOAuthTokenRequest(connection_id=connection_id, required_scopes=required_scopes)
        data = await self._request_json(
            "POST", "/internal/attempt-gateway/oauth-token", json_body=req.model_dump(mode="json")
        )
        return MintOAuthTokenResponse.model_validate(data)

    async def proxy_egress(self, request: EgressProxyRequest) -> EgressProxyResponse:
        data = await self._request_json(
            "POST",
            "/internal/attempt-gateway/egress-proxy",
            json_body=request.model_dump(mode="json"),
        )
        return EgressProxyResponse.model_validate(data)

    async def issue_workflow_credential(self, purpose: str) -> WorkflowCredentialResponse:
        req = WorkflowCredentialRequest(purpose=purpose)
        data = await self._request_json(
            "POST",
            "/internal/attempt-gateway/workflow-credentials",
            json_body=req.model_dump(mode="json"),
        )
        return WorkflowCredentialResponse.model_validate(data)

    async def emit_events(self, events: tuple[GatewayEventItem, ...]) -> None:
        req = EmitEventsRequest(events=events)
        await self._request_json(
            "POST", "/internal/attempt-gateway/events", json_body=req.model_dump(mode="json")
        )

    async def request_approval(
        self, request: ApprovalRequest, *, approval_id: str | None = None
    ) -> ApprovalSubmissionResponse:
        req = RequestApprovalHttp(approval_id=approval_id, request=request)
        data = await self._request_json(
            "POST", "/internal/attempt-gateway/approvals", json_body=req.model_dump(mode="json")
        )
        return ApprovalSubmissionResponse.model_validate(data)

    async def request_budget_topup(
        self, additional_microusd: int, *, additional_tokens: int = 0, topup_id: str | None = None
    ) -> BudgetTopupResponse:
        req = BudgetTopupRequest(
            additional_microusd=additional_microusd,
            additional_tokens=additional_tokens,
            topup_id=topup_id,
        )
        data = await self._request_json(
            "POST", "/internal/attempt-gateway/budget/topup", json_body=req.model_dump(mode="json")
        )
        return BudgetTopupResponse.model_validate(data)

    async def record_budget_usage(
        self, report: BudgetReport, *, usage_id: str | None = None
    ) -> BudgetUsageResponse:
        req = BudgetUsageRequest(
            usage_id=usage_id or f"usg_{secrets.token_urlsafe(12)}",
            report=report,
        )
        data = await self._request_json(
            "POST", "/internal/attempt-gateway/budget/usage", json_body=req.model_dump(mode="json")
        )
        return BudgetUsageResponse.model_validate(data)

    async def poll_control(
        self, *, after_seq: int = 0, wait_seconds: float = 0.0, limit: int = 100
    ) -> ControlPollResponse:
        data = await self._request_json(
            "GET",
            "/internal/attempt-gateway/control",
            params={"after_seq": after_seq, "wait_seconds": wait_seconds, "limit": limit},
        )
        return ControlPollResponse.model_validate(data)

    async def put_blob(
        self, payload: bytes, media_type: str = "application/json"
    ) -> PutBlobResponse:
        req = PutBlobRequest(
            payload_b64=base64.b64encode(payload).decode("ascii"),
            media_type=media_type,
        )
        data = await self._request_json(
            "POST", "/internal/attempt-gateway/blobs/put", json_body=req.model_dump(mode="json")
        )
        return PutBlobResponse.model_validate(data)

    async def get_blob(self, ref: str) -> bytes:
        req = GetBlobRequest(ref=ref)
        data = await self._request_json(
            "POST", "/internal/attempt-gateway/blobs/get", json_body=req.model_dump(mode="json")
        )
        resp = GetBlobResponse.model_validate(data)
        return base64.b64decode(resp.payload_b64.encode("ascii"))
