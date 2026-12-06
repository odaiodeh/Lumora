"""v4 FastAPI router for unified AdmitExecution and ExecutionBudget inspection (DP7c, K-08)."""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import BaseModel, ConfigDict, Field, StrictInt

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
from lumora.operations import ExecutionPlacement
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
