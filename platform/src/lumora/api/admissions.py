"""v4 FastAPI router for unified AdmitExecution, UI run/approvals seams, and ExecutionBudget."""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Response

from lumora.admissions import (
    AdmissionConflictError,
    AdmissionDeniedError,
    AdmissionNotFoundError,
    AdmissionRecord,
    AdmissionValidationError,
    AdmitExecution,
    AdmitExecutionRequest,
    AdmittedExecutionRunner,
    ExecutionRunStatus,
)
from lumora.api.admissions_schemas import (
    AdmissionBudgetSummaryHttp,
    AdmissionSummaryHttpResponse,
    CreateAdmissionHttpRequest,
    ExecuteAdmissionHttpRequest,
    ExecuteAdmissionHttpResponse,
    ExecuteRemoteOperationHttpRequest,
    ReconcileBudgetHoldRequest,
    ResolveApprovalHttpRequest,
    ResolveApprovalHttpResponse,
)
from lumora.api.dependencies import (
    DEFAULT_TENANT_ID,
    HttpServices,
    HumanPrincipal,
    authenticated,
    get_services,
    human_principal,
    owner_key,
)
from lumora.budgets import (
    BudgetConflictError,
    BudgetExceededError,
    BudgetLedger,
    BudgetScopeNotFoundError,
    BudgetScopeSnapshot,
    BudgetValidationError,
    DeadlineExceededError,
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
from lumora.executions.gateway import (
    AttemptGateway,
    ExecutionApprovalRecord,
    GatewayAccessDeniedError,
    GatewayConflictError,
    GatewayPolicyDeniedError,
    GatewayValidationError,
)
from lumora.executions.gateway.adapters.dispatcher import (
    RemoteDispatchResult,
    ZeroVaultExecutionDispatcher,
)
from lumora.operations import (
    MediationContainmentError,
    OperationExecutionError,
    OperationOutcomeUnknownError,
    OperationValidationError,
)
from lumora.policy import PolicyDeniedError
from lumora.sdk import ApprovalDecision
from lumora.services.identity.domain import Identity

_NOT_FOUND = (AdmissionNotFoundError, BudgetScopeNotFoundError, ConnectionNotFoundError)
_FORBIDDEN = (
    AdmissionDeniedError,
    ConnectionAccessError,
    RemoteConnectionPolicyDeniedError,
    PolicyDeniedError,
    GatewayAccessDeniedError,
    GatewayPolicyDeniedError,
    MediationContainmentError,
)
_CONFLICT = (
    AdmissionConflictError,
    BudgetConflictError,
    ConnectionNeedsReauthError,
    ConnectionGrantMismatchError,
    GatewayConflictError,
)
_VALIDATION = (
    AdmissionValidationError,
    BudgetValidationError,
    ConnectionScopeError,
    ConnectionValidationError,
    GatewayValidationError,
    OperationValidationError,
    ValueError,
)


def _translate_error(exc: Exception) -> HTTPException:
    if isinstance(exc, _NOT_FOUND):
        return HTTPException(status_code=404, detail=str(exc))
    if isinstance(exc, _FORBIDDEN):
        return HTTPException(status_code=403, detail=str(exc))
    if isinstance(exc, _CONFLICT):
        return HTTPException(status_code=409, detail=str(exc))
    if isinstance(exc, (BudgetExceededError, DeadlineExceededError)):
        return HTTPException(status_code=402, detail=str(exc))
    if isinstance(exc, _VALIDATION):
        return HTTPException(status_code=422, detail=str(exc))
    if isinstance(exc, (OperationExecutionError, OperationOutcomeUnknownError)):
        return HTTPException(status_code=502, detail=str(exc))
    raise exc


type Services = Annotated[HttpServices, Depends(get_services)]


def _require_admissions(services: Services) -> AdmitExecution:
    if services.admissions is None:
        raise HTTPException(status_code=503, detail="AdmitExecution service is not configured")
    return services.admissions


def _require_runner(services: Services) -> AdmittedExecutionRunner:
    if services.execution_runner is None:
        raise HTTPException(status_code=503, detail="AdmittedExecutionRunner is not configured")
    return services.execution_runner


def _require_budget_ledger(services: Services) -> BudgetLedger:
    if services.budget_ledger is None:
        raise HTTPException(status_code=503, detail="BudgetLedger is not configured")
    return services.budget_ledger


def _require_gateway(services: Services) -> AttemptGateway:
    if services.attempt_gateway is None:
        raise HTTPException(status_code=503, detail="AttemptGateway is not configured")
    return services.attempt_gateway


def _require_remote_dispatcher(services: Services) -> ZeroVaultExecutionDispatcher:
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


async def _resolve_budget_summary(
    record: AdmissionRecord, services: HttpServices
) -> AdmissionBudgetSummaryHttp | None:
    if record.budget is None or services.budget_ledger is None:
        return None
    snap = await services.budget_ledger.get_scope(
        record.root_execution_id, record.budget.scope_ids[0]
    )
    if snap is None:
        return None
    return AdmissionBudgetSummaryHttp(
        scope_id=snap.scope.scope_id,
        spent_microusd=snap.spent_microusd,
        reserved_microusd=snap.reserved_microusd,
        max_cost_microusd=snap.scope.max_cost_microusd,
        spent_tokens=snap.spent_tokens,
        reserved_tokens=snap.reserved_tokens,
        max_tokens=snap.scope.max_tokens,
        overrun_microusd=snap.overrun_microusd,
        overrun_tokens=snap.overrun_tokens,
        deadline_epoch_ms=snap.scope.deadline_epoch_ms,
        exhausted=snap.exhausted,
        exhaustion_mode=snap.scope.exhaustion_mode,
    )


router = APIRouter(prefix="/api/admissions", tags=["admissions"])
budgets_router = APIRouter(prefix="/api/budgets", tags=["budgets"])
type Caller = Annotated[Identity, Depends(authenticated)]
type Operator = Annotated[HumanPrincipal, Depends(_require_budget_operator)]


@router.get("", response_model=list[AdmissionSummaryHttpResponse])
async def list_admissions(
    caller: Caller,
    services: Annotated[HttpServices, Depends(get_services)],
    admissions: Annotated[AdmitExecution, Depends(_require_admissions)],
    program_id: UUID | None = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> list[AdmissionSummaryHttpResponse]:
    """List caller-authorized admissions/executions with durable lifecycle and budget summary."""
    caller_key = owner_key(caller)
    try:
        records = await admissions.list_records(
            tenant_id=DEFAULT_TENANT_ID,
            principal_id=caller_key,
            program_id=program_id,
            limit=limit,
            offset=offset,
        )
        launch_states = await admissions.list_launch_states([r.execution_id for r in records])
        return [
            AdmissionSummaryHttpResponse(
                admission=rec,
                status=(
                    launch_states[rec.execution_id].status
                    if rec.execution_id in launch_states
                    else ExecutionRunStatus.ADMITTED
                ),
                error_message=(
                    launch_states[rec.execution_id].error_message
                    if rec.execution_id in launch_states
                    else None
                ),
                budget_summary=await _resolve_budget_summary(rec, services),
            )
            for rec in records
        ]
    except Exception as exc:
        raise _translate_error(exc) from None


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
        principal_id=owner_key(caller),
        **body.model_dump(),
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
        return await admissions.get_observable_record(
            execution_id, tenant_id=DEFAULT_TENANT_ID, observer_id=owner_key(caller)
        )
    except Exception as exc:
        raise _translate_error(exc) from None


@router.post("/{execution_id}/execute", response_model=ExecuteAdmissionHttpResponse)
async def execute_admitted(
    execution_id: str,
    body: ExecuteAdmissionHttpRequest,
    caller: Caller,
    response: Response,
    services: Annotated[HttpServices, Depends(get_services)],
    admissions: Annotated[AdmitExecution, Depends(_require_admissions)],
    runner: Annotated[AdmittedExecutionRunner, Depends(_require_runner)],
) -> ExecuteAdmissionHttpResponse:
    """Execute an admitted Program Revision through AdmittedExecutionRunner (blocking or async)."""
    response.headers["Cache-Control"] = "no-store"
    caller_key = owner_key(caller)
    try:
        record = await admissions.get_record(
            execution_id, tenant_id=DEFAULT_TENANT_ID, principal_id=caller_key
        )
        approval_handler = (
            services.attempt_gateway.create_local_approval_handler(record)
            if services.attempt_gateway is not None
            else None
        )
        kwargs = {
            "tenant_id": DEFAULT_TENANT_ID,
            "principal_id": caller_key,
            "input_data": body.input_data,
            "host_ports": services.host_ports,
            "approval_handler": approval_handler,
        }
        if not body.wait:
            lifecycle = await runner.launch_local(execution_id, **kwargs)
            return ExecuteAdmissionHttpResponse(
                execution_id=record.execution_id,
                root_execution_id=record.root_execution_id,
                status=lifecycle.status,
            )
        result = await runner.execute_local(execution_id, **kwargs)
        return ExecuteAdmissionHttpResponse(
            execution_id=result.admission.execution_id,
            root_execution_id=result.admission.root_execution_id,
            status=ExecutionRunStatus.COMPLETED,
            output=result.output,
            occurrences=(
                result.occurrence_count
                if result.occurrence_count is not None
                else (
                    len(result.runtime.occurrences.all_occurrences())
                    if result.runtime is not None
                    else 0
                )
            ),
        )
    except Exception as exc:
        raise _translate_error(exc) from None


@router.get("/{execution_id}/approvals", response_model=list[ExecutionApprovalRecord])
async def list_execution_approvals(
    execution_id: str,
    caller: Caller,
    admissions: Annotated[AdmitExecution, Depends(_require_admissions)],
    gateway: Annotated[AttemptGateway, Depends(_require_gateway)],
    pending_only: bool = False,
) -> list[ExecutionApprovalRecord]:
    """List mediated tool approvals for an authorized execution (Action Inbox & live inspector)."""
    try:
        record = await admissions.get_observable_record(
            execution_id, tenant_id=DEFAULT_TENANT_ID, observer_id=owner_key(caller)
        )
        items = await gateway.list_approvals_for_execution(
            execution_id,
            pending_only=pending_only,
            admission_id=str(record.admission_id),
            tenant_id=record.tenant_id,
            principal_id=record.principal_id,
        )
        return list(items)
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
    """Resolve an active attempt-scoped approval (requires principal authority, never read-only)."""
    response.headers["Cache-Control"] = "no-store"
    try:
        record = await admissions.get_record(
            execution_id, tenant_id=DEFAULT_TENANT_ID, principal_id=owner_key(caller)
        )
        decision = ApprovalDecision(
            approved=body.approved, actor_id=owner_key(caller), reason=body.reason
        )
        updated = await gateway.resolve_approval_for_execution(
            execution_id,
            approval_id,
            decision,
            token_id=body.token_id,
            admission_id=str(record.admission_id),
            tenant_id=record.tenant_id,
            principal_id=record.principal_id,
        )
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
            execution_id, tenant_id=DEFAULT_TENANT_ID, principal_id=owner_key(caller)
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
        await admissions.get_observable_record(
            root_execution_id, tenant_id=DEFAULT_TENANT_ID, observer_id=owner_key(caller)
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
