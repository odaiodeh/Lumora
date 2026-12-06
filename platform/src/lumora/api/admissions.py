"""v4 FastAPI router for unified AdmitExecution and ExecutionBudget inspection (DP7c, K-08)."""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import BaseModel, ConfigDict, Field, JsonValue, StrictInt

from lumora.admissions import (
    AdmissionConflictError,
    AdmissionDeniedError,
    AdmissionNotFoundError,
    AdmissionRecord,
    AdmissionValidationError,
    AdmitExecution,
    AdmitExecutionRequest,
)
from lumora.api.dependencies import (
    HttpServices,
    HumanPrincipal,
    authenticated,
    get_services,
    human_principal,
)
from lumora.budgets import (
    BudgetConflictError,
    BudgetExceededError,
    BudgetLedger,
    BudgetScopeNotFoundError,
    BudgetScopeSnapshot,
    BudgetValidationError,
    DeadlineExceededError,
    ExecutionBudgetSpec,
    LedgerEntry,
    LedgerEntryKey,
    ReceiptSource,
    SettlementReceipt,
)
from lumora.connections import (
    ConnectionAccessError,
    ConnectionGrantMismatchError,
    ConnectionNeedsReauthError,
    ConnectionNotFoundError,
    ConnectionScopeError,
    ConnectionValidationError,
    RemoteConnectionPolicyDeniedError,
)
from lumora.executions.domain.budgets import WorkLimits
from lumora.executions.gateway import (
    AttemptGateway,
    GatewayAccessDeniedError,
    GatewayConflictError,
    GatewayPolicyDeniedError,
    GatewayValidationError,
)
from lumora.executions.gateway.adapters.dispatcher import (
    RemoteDispatchResult,
    ZeroVaultExecutionDispatcher,
)
from lumora.operations import ExecutionPlacement
from lumora.policy import PolicyDeniedError
from lumora.sdk import ApprovalDecision
from lumora.services.identity.domain import Identity

DEFAULT_TENANT_ID = "default"


class CreateAdmissionHttpRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    program_id: UUID
    program_revision: int = Field(strict=True, ge=1)
    program_owner_id: str | None = Field(default=None, min_length=1)
    execution_id: str | None = Field(default=None, min_length=1)
    parent_execution_id: str | None = Field(default=None, min_length=1)
    placement: ExecutionPlacement = ExecutionPlacement.TRUSTED
    remote_execution: bool = False
    budget_spec: ExecutionBudgetSpec | None = None
    work_limits: WorkLimits | None = None
    idempotency_key: str | None = Field(default=None, min_length=1, max_length=128)
    connection_overrides: dict[UUID, UUID] = Field(default_factory=dict)


class ReconcileBudgetHoldRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    execution_id: str = Field(min_length=1)
    call_key: str = Field(min_length=1)
    attempt: int = Field(strict=True, ge=1)
    receipt_id: str = Field(min_length=1)
    actual_cost_microusd: StrictInt | None = Field(default=None, ge=0)
    actual_tokens: StrictInt | None = Field(default=None, ge=0)
    audit_reason: str = Field(min_length=1)


class ResolveApprovalHttpRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    approved: bool
    reason: str = ""


class ResolveApprovalHttpResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")
    execution_id: str
    approval_id: str
    decision: ApprovalDecision


class ExecuteRemoteOperationHttpRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    call_key: str | None = Field(default=None, min_length=1)
    attempt: int = Field(default=1, strict=True, ge=1)
    slot_path: str | None = None
    operation_key: str | None = None
    input_data: dict[str, JsonValue] = Field(default_factory=dict)
    reserved_microusd: StrictInt | None = Field(default=None, ge=0)


def _owner_key(caller: Identity) -> str:
    return f"{caller.type.value}:{caller.id}"


def _translate_error(exc: Exception) -> HTTPException:
    if isinstance(
        exc, (AdmissionNotFoundError, BudgetScopeNotFoundError, ConnectionNotFoundError)
    ):
        return HTTPException(status_code=404, detail=str(exc))
    if isinstance(
        exc,
        (
            AdmissionDeniedError,
            ConnectionAccessError,
            RemoteConnectionPolicyDeniedError,
            PolicyDeniedError,
            GatewayAccessDeniedError,
            GatewayPolicyDeniedError,
        ),
    ):
        return HTTPException(status_code=403, detail=str(exc))
    if isinstance(
        exc,
        (
            AdmissionConflictError,
            BudgetConflictError,
            ConnectionNeedsReauthError,
            ConnectionGrantMismatchError,
            GatewayConflictError,
        ),
    ):
        return HTTPException(status_code=409, detail=str(exc))
    if isinstance(exc, (BudgetExceededError, DeadlineExceededError)):
        return HTTPException(status_code=402, detail=str(exc))
    if isinstance(
        exc,
        (
            AdmissionValidationError,
            BudgetValidationError,
            ConnectionScopeError,
            ConnectionValidationError,
            GatewayValidationError,
            ValueError,
        ),
    ):
        return HTTPException(status_code=422, detail=str(exc))
    raise exc


def _require_admissions(
    services: Annotated[HttpServices, Depends(get_services)],
) -> AdmitExecution:
    if services.admissions is None:
        raise HTTPException(status_code=503, detail="AdmitExecution service is not configured")
    return services.admissions


def _require_budget_ledger(
    services: Annotated[HttpServices, Depends(get_services)],
) -> BudgetLedger:
    if services.budget_ledger is None:
        raise HTTPException(status_code=503, detail="BudgetLedger is not configured")
    return services.budget_ledger


def _require_gateway(
    services: Annotated[HttpServices, Depends(get_services)],
) -> AttemptGateway:
    if services.attempt_gateway is None:
        raise HTTPException(status_code=503, detail="AttemptGateway is not configured")
    return services.attempt_gateway


def _require_remote_dispatcher(
    services: Annotated[HttpServices, Depends(get_services)],
) -> ZeroVaultExecutionDispatcher:
    if services.remote_dispatcher is None:
        raise HTTPException(
            status_code=503, detail="ZeroVaultExecutionDispatcher is not configured"
        )
    return services.remote_dispatcher


async def _require_budget_operator(
    principal: Annotated[HumanPrincipal, Depends(human_principal)],
    services: Annotated[HttpServices, Depends(get_services)],
) -> HumanPrincipal:
    authorizer = services.budget_operator_access or services.configuration
    if authorizer is None or not await authorizer.allowed(principal.user):
        raise HTTPException(
            status_code=403,
            detail="Audited budget hold reconciliation requires platform operator privileges",
        )
    return principal


router = APIRouter(prefix="/api/admissions", tags=["admissions"])
budgets_router = APIRouter(prefix="/api/budgets", tags=["budgets"])
type Caller = Annotated[Identity, Depends(authenticated)]
type Operator = Annotated[HumanPrincipal, Depends(_require_budget_operator)]


@router.post("", response_model=AdmissionRecord, status_code=201)
async def admit_execution(
    body: CreateAdmissionHttpRequest,
    caller: Caller,
    response: Response,
    admissions: Annotated[AdmitExecution, Depends(_require_admissions)],
) -> AdmissionRecord:
    response.headers["Cache-Control"] = "no-store"
    req = AdmitExecutionRequest(
        tenant_id=DEFAULT_TENANT_ID,
        principal_id=_owner_key(caller),
        program_id=body.program_id,
        program_revision=body.program_revision,
        program_owner_id=body.program_owner_id,
        execution_id=body.execution_id,
        parent_execution_id=body.parent_execution_id,
        placement=body.placement,
        remote_execution=body.remote_execution,
        budget_spec=body.budget_spec,
        work_limits=body.work_limits,
        idempotency_key=body.idempotency_key,
        connection_overrides=body.connection_overrides,
    )
    try:
        return await admissions.admit(req)
    except Exception as exc:
        raise _translate_error(exc) from None


@router.get("/{execution_id}", response_model=AdmissionRecord)
async def get_admission(
    execution_id: str,
    caller: Caller,
    admissions: Annotated[AdmitExecution, Depends(_require_admissions)],
) -> AdmissionRecord:
    try:
        return await admissions.get_record(
            execution_id, tenant_id=DEFAULT_TENANT_ID, principal_id=_owner_key(caller)
        )
    except Exception as exc:
        raise _translate_error(exc) from None


@router.post(
    "/{execution_id}/approvals/{approval_id}/resolve",
    response_model=ResolveApprovalHttpResponse,
)
async def resolve_execution_approval(
    execution_id: str,
    approval_id: str,
    body: ResolveApprovalHttpRequest,
    caller: Caller,
    response: Response,
    admissions: Annotated[AdmitExecution, Depends(_require_admissions)],
    gateway: Annotated[AttemptGateway, Depends(_require_gateway)],
) -> ResolveApprovalHttpResponse:
    """Resolve an active Zero-Vault attempt approval and push ApprovalFrame on its downlink."""
    response.headers["Cache-Control"] = "no-store"
    try:
        await admissions.get_record(
            execution_id, tenant_id=DEFAULT_TENANT_ID, principal_id=_owner_key(caller)
        )
        decision = ApprovalDecision(
            approved=body.approved,
            actor_id=_owner_key(caller),
            reason=body.reason,
        )
        updated = await gateway.resolve_approval_for_execution(execution_id, approval_id, decision)
        return ResolveApprovalHttpResponse(
            execution_id=execution_id,
            approval_id=updated.approval_id,
            decision=updated.decision or decision,
        )
    except Exception as exc:
        raise _translate_error(exc) from None


@router.post("/{execution_id}/execute-remote", response_model=RemoteDispatchResult)
async def execute_admitted_remote(
    execution_id: str,
    body: ExecuteRemoteOperationHttpRequest,
    caller: Caller,
    response: Response,
    admissions: Annotated[AdmitExecution, Depends(_require_admissions)],
    dispatcher: Annotated[ZeroVaultExecutionDispatcher, Depends(_require_remote_dispatcher)],
) -> RemoteDispatchResult:
    """Dispatch an admitted operation through Run Engine RE-09 out-of-band attempt_envelope."""
    response.headers["Cache-Control"] = "no-store"
    try:
        await admissions.get_record(
            execution_id, tenant_id=DEFAULT_TENANT_ID, principal_id=_owner_key(caller)
        )
        return await dispatcher.execute_admitted_operation(
            execution_id=execution_id,
            call_key=body.call_key,
            attempt=body.attempt,
            slot_path=body.slot_path,
            operation_key=body.operation_key,
            input_data=body.input_data,
            reserved_microusd=body.reserved_microusd,
        )
    except Exception as exc:
        raise _translate_error(exc) from None


@budgets_router.get("/{root_execution_id}/scopes", response_model=list[BudgetScopeSnapshot])
async def list_budget_scopes(
    root_execution_id: str,
    caller: Caller,
    admissions: Annotated[AdmitExecution, Depends(_require_admissions)],
    ledger: Annotated[BudgetLedger, Depends(_require_budget_ledger)],
) -> list[BudgetScopeSnapshot]:
    try:
        await admissions.get_record(
            root_execution_id, tenant_id=DEFAULT_TENANT_ID, principal_id=_owner_key(caller)
        )
        return list(await ledger.list_scopes(root_execution_id))
    except Exception as exc:
        raise _translate_error(exc) from None


@budgets_router.post("/{root_execution_id}/reconcile", response_model=LedgerEntry)
async def reconcile_budget_hold(
    root_execution_id: str,
    body: ReconcileBudgetHoldRequest,
    operator: Operator,
    admissions: Annotated[AdmitExecution, Depends(_require_admissions)],
    ledger: Annotated[BudgetLedger, Depends(_require_budget_ledger)],
) -> LedgerEntry:
    """Audited operator-only reconciliation releasing an OUTCOME_UNKNOWN hold (B-04)."""
    try:
        await admissions.get_record_for_operator(root_execution_id)
        key = LedgerEntryKey(
            execution_id=body.execution_id, call_key=body.call_key, attempt=body.attempt
        )
        receipt = SettlementReceipt(
            receipt_id=body.receipt_id,
            source=ReceiptSource.AUDITED_OPERATOR,
            actual_cost_microusd=body.actual_cost_microusd,
            actual_tokens=body.actual_tokens,
            actor_id=f"user:{operator.user.id}",
            audit_reason=body.audit_reason,
        )
        return await ledger.reconcile_hold(root_execution_id, key, receipt)
    except Exception as exc:
        raise _translate_error(exc) from None
