"""v4 FastAPI router for DP8 Subscriptions & authenticated trigger ingress (K-08)."""

import json
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field, JsonValue, SecretStr

from lumora.admissions import (
    AdmissionConflictError,
    AdmissionDeniedError,
    AdmissionNotFoundError,
    AdmissionValidationError,
)
from lumora.admissions.subscriptions import (
    CreateSubscriptionRequest,
    EventSource,
    ServicePrincipal,
    SubscriptionAccessError,
    SubscriptionAuthError,
    SubscriptionConflictError,
    SubscriptionNotFoundError,
    SubscriptionPublicView,
    SubscriptionService,
    SubscriptionStateError,
    SubscriptionStatus,
    SubscriptionValidationError,
    TriggerDispatchResult,
    UpdateSubscriptionRequest,
)
from lumora.api.dependencies import HttpServices, authenticated, get_services
from lumora.budgets import BudgetExceededError, DeadlineExceededError, ExecutionBudgetSpec
from lumora.connections import (
    ConnectionAccessError,
    ConnectionGrantMismatchError,
    ConnectionNeedsReauthError,
    ConnectionNotFoundError,
    ConnectionScopeError,
    RemoteConnectionPolicyDeniedError,
)
from lumora.executions.domain.budgets import WorkLimits
from lumora.operations import ExecutionPlacement
from lumora.policy import PolicyDeniedError
from lumora.services.identity.domain import Identity

DEFAULT_TENANT_ID = "default"


class CreateSubscriptionHttpRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(min_length=1, max_length=128)
    event_source: EventSource
    program_id: UUID
    program_revision: int = Field(strict=True, ge=1)
    run_as: ServicePrincipal
    placement: ExecutionPlacement = ExecutionPlacement.TRUSTED
    remote_execution: bool = False
    budget_spec: ExecutionBudgetSpec | None = None
    work_limits: WorkLimits | None = None
    default_input: dict[str, JsonValue] = Field(default_factory=dict)
    webhook_secret: SecretStr | None = None


class UpdateSubscriptionHttpRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str | None = Field(default=None, min_length=1, max_length=128)
    event_source: EventSource | None = None
    program_id: UUID | None = None
    program_revision: int | None = Field(default=None, strict=True, ge=1)
    run_as: ServicePrincipal | None = None
    placement: ExecutionPlacement | None = None
    remote_execution: bool | None = None
    budget_spec: ExecutionBudgetSpec | None = None
    work_limits: WorkLimits | None = None
    default_input: dict[str, JsonValue] | None = None
    webhook_secret: SecretStr | None = None
    expected_version: int = Field(strict=True, ge=1)


class StatusUpdateHttpRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    status: SubscriptionStatus
    expected_version: int = Field(strict=True, ge=1)


class TriggerDispatchHttpRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    event_id: str = Field(min_length=1, max_length=128)
    payload: dict[str, JsonValue] = Field(default_factory=dict)


def _owner_key(caller: Identity) -> str:
    return f"{caller.type.value}:{caller.id}"


def _translate_error(exc: Exception) -> HTTPException:
    if isinstance(exc, SubscriptionAuthError):
        return HTTPException(status_code=401, detail=str(exc))
    if isinstance(
        exc, (SubscriptionNotFoundError, AdmissionNotFoundError, ConnectionNotFoundError)
    ):
        return HTTPException(status_code=404, detail=str(exc))
    if isinstance(
        exc,
        (
            SubscriptionAccessError,
            AdmissionDeniedError,
            ConnectionAccessError,
            RemoteConnectionPolicyDeniedError,
            PolicyDeniedError,
        ),
    ):
        return HTTPException(status_code=403, detail=str(exc))
    if isinstance(
        exc,
        (
            SubscriptionConflictError,
            SubscriptionStateError,
            AdmissionConflictError,
            ConnectionNeedsReauthError,
            ConnectionGrantMismatchError,
        ),
    ):
        return HTTPException(status_code=409, detail=str(exc))
    if isinstance(exc, (BudgetExceededError, DeadlineExceededError)):
        return HTTPException(status_code=402, detail=str(exc))
    if isinstance(
        exc,
        (
            SubscriptionValidationError,
            AdmissionValidationError,
            ConnectionScopeError,
            ValueError,
        ),
    ):
        return HTTPException(status_code=422, detail=str(exc))
    raise exc


def _require_subscriptions(
    services: Annotated[HttpServices, Depends(get_services)],
) -> SubscriptionService:
    if services.subscriptions is None:
        raise HTTPException(status_code=503, detail="Subscription service is not configured")
    return services.subscriptions


router = APIRouter(prefix="/api/subscriptions", tags=["subscriptions"])
type Caller = Annotated[Identity, Depends(authenticated)]
type SubSvc = Annotated[SubscriptionService, Depends(_require_subscriptions)]


@router.post("", response_model=SubscriptionPublicView, status_code=201)
async def create_subscription(
    body: CreateSubscriptionHttpRequest,
    caller: Caller,
    response: Response,
    subscriptions: SubSvc,
) -> SubscriptionPublicView:
    response.headers["Cache-Control"] = "no-store"
    req = CreateSubscriptionRequest(
        tenant_id=DEFAULT_TENANT_ID,
        owner_id=_owner_key(caller),
        name=body.name,
        event_source=body.event_source,
        program_id=body.program_id,
        program_revision=body.program_revision,
        run_as=body.run_as,
        placement=body.placement,
        remote_execution=body.remote_execution,
        budget_spec=body.budget_spec,
        work_limits=body.work_limits,
        default_input=body.default_input,
        webhook_secret=body.webhook_secret,
    )
    try:
        created = await subscriptions.create(req)
        return created.to_public_view()
    except Exception as exc:
        raise _translate_error(exc) from None


@router.get("", response_model=list[SubscriptionPublicView])
async def list_subscriptions(
    caller: Caller,
    subscriptions: SubSvc,
) -> list[SubscriptionPublicView]:
    items = await subscriptions.list_by_owner(
        tenant_id=DEFAULT_TENANT_ID, owner_id=_owner_key(caller)
    )
    return [item.to_public_view() for item in items]


@router.get("/{subscription_id}", response_model=SubscriptionPublicView)
async def get_subscription(
    subscription_id: UUID,
    caller: Caller,
    subscriptions: SubSvc,
) -> SubscriptionPublicView:
    try:
        item = await subscriptions.get(
            subscription_id, tenant_id=DEFAULT_TENANT_ID, owner_id=_owner_key(caller)
        )
        return item.to_public_view()
    except Exception as exc:
        raise _translate_error(exc) from None


@router.put("/{subscription_id}", response_model=SubscriptionPublicView)
async def update_subscription(
    subscription_id: UUID,
    body: UpdateSubscriptionHttpRequest,
    caller: Caller,
    subscriptions: SubSvc,
) -> SubscriptionPublicView:
    patch = UpdateSubscriptionRequest(
        name=body.name,
        event_source=body.event_source,
        program_id=body.program_id,
        program_revision=body.program_revision,
        run_as=body.run_as,
        placement=body.placement,
        remote_execution=body.remote_execution,
        budget_spec=body.budget_spec,
        work_limits=body.work_limits,
        default_input=body.default_input,
        webhook_secret=body.webhook_secret,
        expected_version=body.expected_version,
    )
    try:
        updated = await subscriptions.update(
            subscription_id,
            tenant_id=DEFAULT_TENANT_ID,
            owner_id=_owner_key(caller),
            patch=patch,
        )
        return updated.to_public_view()
    except Exception as exc:
        raise _translate_error(exc) from None


@router.post("/{subscription_id}/status", response_model=SubscriptionPublicView)
async def update_subscription_status(
    subscription_id: UUID,
    body: StatusUpdateHttpRequest,
    caller: Caller,
    subscriptions: SubSvc,
) -> SubscriptionPublicView:
    try:
        updated = await subscriptions.set_status(
            subscription_id,
            tenant_id=DEFAULT_TENANT_ID,
            owner_id=_owner_key(caller),
            status=body.status,
            expected_version=body.expected_version,
        )
        return updated.to_public_view()
    except Exception as exc:
        raise _translate_error(exc) from None


@router.delete("/{subscription_id}", status_code=204)
async def delete_subscription(
    subscription_id: UUID,
    caller: Caller,
    subscriptions: SubSvc,
    expected_version: Annotated[int, Query(ge=1)],
) -> Response:
    try:
        await subscriptions.delete(
            subscription_id,
            tenant_id=DEFAULT_TENANT_ID,
            owner_id=_owner_key(caller),
            expected_version=expected_version,
        )
        return Response(status_code=204)
    except Exception as exc:
        raise _translate_error(exc) from None


@router.post("/{subscription_id}/dispatch", response_model=TriggerDispatchResult, status_code=201)
async def dispatch_subscription_trigger(
    subscription_id: UUID,
    body: TriggerDispatchHttpRequest,
    caller: Caller,
    response: Response,
    subscriptions: SubSvc,
) -> TriggerDispatchResult:
    """Owner-authorized trigger dispatch routing strictly through AdmitExecution."""
    response.headers["Cache-Control"] = "no-store"
    try:
        await subscriptions.get(
            subscription_id, tenant_id=DEFAULT_TENANT_ID, owner_id=_owner_key(caller)
        )
        return await subscriptions.dispatch_trigger(
            subscription_id,
            tenant_id=DEFAULT_TENANT_ID,
            event_id=body.event_id,
            payload=body.payload,
        )
    except Exception as exc:
        raise _translate_error(exc) from None


@router.post("/webhooks/{path_slug}", response_model=TriggerDispatchResult, status_code=201)
async def ingest_webhook_trigger(
    path_slug: str,
    request: Request,
    response: Response,
    subscriptions: SubSvc,
) -> TriggerDispatchResult:
    """HMAC-SHA256 authenticated webhook ingress routing strictly through AdmitExecution."""
    response.headers["Cache-Control"] = "no-store"
    raw_body = await request.body()
    event_id = request.headers.get("X-Lumora-Event-Id", "").strip()
    if not event_id:
        raise HTTPException(status_code=422, detail="Missing X-Lumora-Event-Id header")
    try:
        parsed_body = json.loads(raw_body.decode("utf-8")) if raw_body else {}
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise HTTPException(status_code=422, detail="Webhook body must be valid JSON") from None
    if not isinstance(parsed_body, dict):
        raise HTTPException(status_code=422, detail="Webhook JSON body must be an object")

    try:
        return await subscriptions.ingest_webhook(
            tenant_id=DEFAULT_TENANT_ID,
            path_slug=path_slug,
            event_id=event_id,
            raw_body=raw_body,
            request_headers=request.headers,
            payload=parsed_body,
        )
    except Exception as exc:
        raise _translate_error(exc) from None
