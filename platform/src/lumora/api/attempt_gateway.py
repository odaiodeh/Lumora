"""Internal Control-Plane FastAPI router for Zero-Vault AttemptGateway (S-05)."""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response

from lumora.api.dependencies import HttpServices, get_services
from lumora.budgets import BudgetExceededError, DeadlineExceededError
from lumora.connections import (
    ConnectionAccessError,
    ConnectionGrantMismatchError,
    ConnectionNeedsReauthError,
    ConnectionNotFoundError,
    ConnectionScopeError,
)
from lumora.executions.gateway import (
    ApprovalSubmissionResponse,
    AttemptGateway,
    AttemptSessionInfo,
    AttemptTokenError,
    BudgetTopupRequest,
    BudgetTopupResponse,
    BudgetUsageRequest,
    BudgetUsageResponse,
    ControlPollResponse,
    EgressProxyRequest,
    EgressProxyResponse,
    EmitEventsRequest,
    EmitEventsResponse,
    GatewayAccessDeniedError,
    GatewayConflictError,
    GatewayPolicyDeniedError,
    GatewayResourceView,
    GatewayValidationError,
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
from lumora.policy import PolicyDeniedError
from lumora.resources.errors import DestinationDeniedError


def _extract_bearer_token(request: Request) -> str:
    auth = request.headers.get("Authorization", "")
    scheme, _, token = auth.partition(" ")
    if scheme.lower() != "bearer" or not token.strip():
        raise HTTPException(status_code=401, detail="Missing or malformed AttemptToken bearer")
    return token.strip()


def _require_gateway(
    services: Annotated[HttpServices, Depends(get_services)],
) -> AttemptGateway:
    if services.attempt_gateway is None:
        raise HTTPException(status_code=503, detail="AttemptGateway is not configured")
    return services.attempt_gateway


def _translate_error(exc: Exception) -> HTTPException:
    if isinstance(exc, AttemptTokenError):
        return HTTPException(status_code=401, detail=str(exc))
    if isinstance(
        exc,
        (
            GatewayAccessDeniedError,
            GatewayPolicyDeniedError,
            PolicyDeniedError,
            ConnectionAccessError,
            DestinationDeniedError,
        ),
    ):
        return HTTPException(status_code=403, detail=str(exc))
    if isinstance(exc, ConnectionNotFoundError):
        return HTTPException(status_code=404, detail=str(exc))
    if isinstance(
        exc, (GatewayConflictError, ConnectionNeedsReauthError, ConnectionGrantMismatchError)
    ):
        return HTTPException(status_code=409, detail=str(exc))
    if isinstance(exc, (BudgetExceededError, DeadlineExceededError)):
        return HTTPException(status_code=402, detail=str(exc))
    if isinstance(exc, (GatewayValidationError, ConnectionScopeError, ValueError)):
        return HTTPException(status_code=422, detail=str(exc))
    raise exc


router = APIRouter(prefix="/internal/attempt-gateway", tags=["attempt-gateway"])
type BearerToken = Annotated[str, Depends(_extract_bearer_token)]
type GatewayDep = Annotated[AttemptGateway, Depends(_require_gateway)]


@router.get("/session", response_model=AttemptSessionInfo)
async def get_attempt_session(
    token: BearerToken,
    gateway: GatewayDep,
    response: Response,
) -> AttemptSessionInfo:
    """Authenticate active AttemptToken before receiver starts executing work."""
    response.headers["Cache-Control"] = "no-store"
    try:
        return await gateway.get_session_info(token)
    except Exception as exc:
        raise _translate_error(exc) from None


@router.get("/control", response_model=ControlPollResponse)
async def poll_control_stream(
    token: BearerToken,
    gateway: GatewayDep,
    response: Response,
    after_seq: Annotated[int, Query(ge=0)] = 0,
    wait_seconds: Annotated[float, Query(ge=0.0, le=30.0)] = 0.0,
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
) -> ControlPollResponse:
    """Cursor-resumable discriminated ControlEnvelope downlink (approvals, cancel, budget_topup)."""
    response.headers["Cache-Control"] = "no-store"
    try:
        return await gateway.poll_control(
            token, after_seq=after_seq, wait_seconds=wait_seconds, limit=limit
        )
    except Exception as exc:
        raise _translate_error(exc) from None


@router.get("/resources/{resource_id}", response_model=GatewayResourceView)
async def get_scoped_resource(
    resource_id: UUID,
    token: BearerToken,
    gateway: GatewayDep,
    response: Response,
) -> GatewayResourceView:
    response.headers["Cache-Control"] = "no-store"
    try:
        return await gateway.get_resource_view(token, resource_id)
    except Exception as exc:
        raise _translate_error(exc) from None


@router.post("/secrets", response_model=RedeemSecretResponse)
async def redeem_static_secret(
    body: RedeemSecretRequest,
    token: BearerToken,
    gateway: GatewayDep,
    response: Response,
) -> RedeemSecretResponse:
    response.headers["Cache-Control"] = "no-store"
    try:
        return await gateway.redeem_secret(token, body)
    except Exception as exc:
        raise _translate_error(exc) from None


@router.post("/oauth-token", response_model=MintOAuthTokenResponse)
async def mint_oauth_token(
    body: MintOAuthTokenRequest,
    token: BearerToken,
    gateway: GatewayDep,
    response: Response,
) -> MintOAuthTokenResponse:
    response.headers["Cache-Control"] = "no-store"
    try:
        return await gateway.mint_oauth_token(token, body)
    except Exception as exc:
        raise _translate_error(exc) from None


@router.post("/egress-proxy", response_model=EgressProxyResponse)
async def egress_auth_proxy(
    body: EgressProxyRequest,
    token: BearerToken,
    gateway: GatewayDep,
    response: Response,
) -> EgressProxyResponse:
    response.headers["Cache-Control"] = "no-store"
    try:
        return await gateway.proxy_egress(token, body)
    except Exception as exc:
        raise _translate_error(exc) from None


@router.post("/workflow-credentials", response_model=WorkflowCredentialResponse)
async def issue_workflow_credential(
    body: WorkflowCredentialRequest,
    token: BearerToken,
    gateway: GatewayDep,
    response: Response,
) -> WorkflowCredentialResponse:
    response.headers["Cache-Control"] = "no-store"
    try:
        return await gateway.issue_workflow_credential(token, body)
    except Exception as exc:
        raise _translate_error(exc) from None


@router.post("/events", response_model=EmitEventsResponse)
async def emit_attempt_events(
    body: EmitEventsRequest,
    token: BearerToken,
    gateway: GatewayDep,
    response: Response,
) -> EmitEventsResponse:
    response.headers["Cache-Control"] = "no-store"
    try:
        return await gateway.emit_events(token, body)
    except Exception as exc:
        raise _translate_error(exc) from None


@router.post("/approvals", response_model=ApprovalSubmissionResponse, status_code=201)
async def submit_attempt_approval(
    body: RequestApprovalHttp,
    token: BearerToken,
    gateway: GatewayDep,
    response: Response,
) -> ApprovalSubmissionResponse:
    response.headers["Cache-Control"] = "no-store"
    try:
        return await gateway.request_approval(token, body)
    except Exception as exc:
        raise _translate_error(exc) from None


@router.post("/budget/topup", response_model=BudgetTopupResponse)
async def request_attempt_budget_topup(
    body: BudgetTopupRequest,
    token: BearerToken,
    gateway: GatewayDep,
    response: Response,
) -> BudgetTopupResponse:
    response.headers["Cache-Control"] = "no-store"
    try:
        return await gateway.request_budget_topup(token, body)
    except Exception as exc:
        raise _translate_error(exc) from None


@router.post("/budget/usage", response_model=BudgetUsageResponse)
async def record_attempt_budget_usage(
    body: BudgetUsageRequest,
    token: BearerToken,
    gateway: GatewayDep,
    response: Response,
) -> BudgetUsageResponse:
    response.headers["Cache-Control"] = "no-store"
    try:
        return await gateway.record_budget_usage(token, body)
    except Exception as exc:
        raise _translate_error(exc) from None


@router.post("/blobs/put", response_model=PutBlobResponse)
async def put_scoped_attempt_blob(
    body: PutBlobRequest,
    token: BearerToken,
    gateway: GatewayDep,
    response: Response,
) -> PutBlobResponse:
    response.headers["Cache-Control"] = "no-store"
    try:
        return await gateway.put_blob(token, body)
    except Exception as exc:
        raise _translate_error(exc) from None


@router.post("/blobs/get", response_model=GetBlobResponse)
async def get_scoped_attempt_blob(
    body: GetBlobRequest,
    token: BearerToken,
    gateway: GatewayDep,
    response: Response,
) -> GetBlobResponse:
    response.headers["Cache-Control"] = "no-store"
    try:
        return await gateway.get_blob(token, body)
    except Exception as exc:
        raise _translate_error(exc) from None
