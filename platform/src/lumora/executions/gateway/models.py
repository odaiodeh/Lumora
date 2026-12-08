"""Wire request/response models for /internal/attempt-gateway/* endpoints (DP9, S-05)."""

from typing import Literal
from uuid import UUID

from pydantic import Field, JsonValue, StrictInt

from lumora.operations.mediation import ExecutionPlacement
from lumora.sdk import (
    ApprovalDecision,
    ApprovalRequest,
    BudgetReport,
    SdkModel,
    StreamDelivery,
)
from lumora.sdk.keys import NonNegStrictInt


class AttemptSessionInfo(SdkModel):
    """Authoritative attempt session metadata returned by GET /internal/attempt-gateway/session."""

    token_id: str
    root_execution_id: str
    execution_id: str
    call_key: str
    attempt: int = Field(strict=True, ge=1)
    placement: ExecutionPlacement
    operation_key: str | None = None
    deadline_epoch_ms: StrictInt | None = Field(default=None, ge=0)
    remaining_ms: StrictInt | None = Field(default=None, ge=0)
    remaining_microusd: NonNegStrictInt | None = None
    egress_proxy_required: bool = False
    grant_connection_by_resource: dict[UUID, UUID] = Field(default_factory=dict)


class GatewayResourceView(SdkModel):
    """Non-secret saved Resource projection served strictly within the attempt's Ref[P] DAG."""

    resource_id: UUID
    owner_id: str
    type_key: str
    name: str
    version: int = Field(strict=True, ge=1)
    config: dict[str, JsonValue] = Field(default_factory=dict)
    secret_paths: tuple[str, ...] = ()


class RedeemSecretRequest(SdkModel):
    """Request redeeming one static secret field from a resource in the attempt's Ref[P] DAG."""

    resource_id: UUID
    field: str = Field(min_length=1, max_length=256)


class RedeemSecretResponse(SdkModel):
    """Redeemed static secret value (always returned with Cache-Control: no-store)."""

    resource_id: UUID
    field: str
    value: str = Field(repr=False)


class MintOAuthTokenRequest(SdkModel):
    """Request minting a JIT OAuth access token for a pinned Connection grant."""

    connection_id: UUID
    required_scopes: tuple[str, ...] = ()


class MintOAuthTokenResponse(SdkModel):
    """Short-lived JIT OAuth access token for trusted remote receivers."""

    connection_id: UUID
    grant_version: int = Field(strict=True, ge=1)
    access_token: str = Field(repr=False)
    expires_at_epoch_ms: StrictInt = Field(ge=0)
    scopes: tuple[str, ...] = ()


class WorkflowCredentialRequest(SdkModel):
    """Request issuing a root-scoped workflow credential for a specific purpose."""

    purpose: str = Field(min_length=1, max_length=64)


class WorkflowCredentialResponse(SdkModel):
    """Root-scoped short-lived workflow credential clamped to the attempt's exp."""

    purpose: str
    token: str = Field(repr=False)
    expires_at_epoch_ms: StrictInt = Field(ge=0)


class GatewayEventItem(SdkModel):
    """Single stream event item emitted by a remote receiver (DELTA | LATEST | DURABLE)."""

    event_type: str = Field(min_length=1, max_length=128)
    delivery: StreamDelivery = StreamDelivery.DURABLE
    payload: dict[str, JsonValue] = Field(default_factory=dict)


class EmitEventsRequest(SdkModel):
    """Micro-batched event upload from a remote receiver."""

    events: tuple[GatewayEventItem, ...] = Field(min_length=1, max_length=256)


class EmitEventsResponse(SdkModel):
    """Acknowledgement of accepted and taint-redacted events."""

    accepted: int = Field(strict=True, ge=0)
    total_recorded: int = Field(strict=True, ge=0)


class RequestApprovalHttp(SdkModel):
    """Submit a mediated HITL tool approval request for a Mediation.FULL attempt."""

    approval_id: str | None = Field(default=None, min_length=1, max_length=128)
    request: ApprovalRequest


class ApprovalSubmissionResponse(SdkModel):
    """Initial status of a mediated approval submission."""

    approval_id: str
    status: Literal["pending", "decided"]
    decision: ApprovalDecision | None = None


class BudgetTopupRequest(SdkModel):
    """Incremental micro-USD and token top-up request from a multi-turn Operation."""

    additional_microusd: NonNegStrictInt
    additional_tokens: NonNegStrictInt = 0
    topup_id: str | None = Field(default=None, min_length=1, max_length=128)


class BudgetTopupResponse(SdkModel):
    """Outcome of an incremental budget top-up."""

    topup_id: str
    approved: bool
    remaining_microusd: NonNegStrictInt | None = None
    reason: str = ""


class BudgetUsageRequest(SdkModel):
    """Replay-idempotent exact integer micro-USD and token usage report from a remote attempt."""

    usage_id: str = Field(min_length=1, max_length=128)
    report: BudgetReport


class BudgetUsageResponse(SdkModel):
    """Acknowledgement of recorded attempt usage."""

    recorded: bool = True
    remaining_microusd: NonNegStrictInt | None = None


class EgressProxyRequest(SdkModel):
    """Control-Plane Egress Auth Proxy request injecting Bearer auth strictly on the wire."""

    connection_id: UUID
    method: str = Field(min_length=1, max_length=16)
    url: str = Field(min_length=1, max_length=4096)
    headers: dict[str, str] = Field(default_factory=dict)
    params: dict[str, str] = Field(default_factory=dict)
    json_body: JsonValue = None
    body_b64: str | None = None
    timeout_seconds: float | None = Field(default=None, gt=0, le=300)


class EgressProxyResponse(SdkModel):
    """Taint-redacted upstream HTTP response returned by EgressAuthProxy."""

    status_code: int = Field(strict=True, ge=100, le=599)
    headers: dict[str, str] = Field(default_factory=dict)
    body_b64: str = ""


class PutBlobRequest(SdkModel):
    """POST /internal/attempt-gateway/blobs/put request for Zero-Vault Claim-Check spill."""

    payload_b64: str = Field(min_length=1)
    media_type: str = Field(default="application/json", min_length=1)


class PutBlobResponse(SdkModel):
    """POST /internal/attempt-gateway/blobs/put response returning authoritative scrubbed ref."""

    ref: str = Field(min_length=1)
    sha256: str = Field(min_length=64, max_length=64)
    size_bytes: int = Field(ge=0)


class GetBlobRequest(SdkModel):
    """POST /internal/attempt-gateway/blobs/get request for Zero-Vault Claim-Check hydration."""

    ref: str = Field(min_length=1)


class GetBlobResponse(SdkModel):
    """POST /internal/attempt-gateway/blobs/get response carrying scoped blob bytes."""

    payload_b64: str = Field(min_length=1)
