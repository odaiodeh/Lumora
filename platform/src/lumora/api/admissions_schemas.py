"""HTTP request/response schemas for /api/admissions and /api/budgets endpoints."""

from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, JsonValue, StrictInt

from lumora.admissions import AdmissionRecord, ExecutionRunStatus
from lumora.budgets import BudgetExhaustionMode, ExecutionBudgetSpec
from lumora.executions.domain.budgets import WorkLimits
from lumora.operations import ExecutionPlacement
from lumora.sdk import ApprovalDecision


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


class ExecuteAdmissionHttpRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    input_data: dict[str, JsonValue] = Field(default_factory=dict)
    wait: bool = True


class ExecuteAdmissionHttpResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")
    execution_id: str
    root_execution_id: str
    status: ExecutionRunStatus
    output: JsonValue = None
    occurrences: int = Field(default=0, ge=0)


class AdmissionBudgetSummaryHttp(BaseModel):
    model_config = ConfigDict(extra="forbid")
    scope_id: str
    spent_microusd: StrictInt = Field(default=0, ge=0)
    reserved_microusd: StrictInt = Field(default=0, ge=0)
    max_cost_microusd: StrictInt | None = Field(default=None, ge=0)
    spent_tokens: StrictInt = Field(default=0, ge=0)
    reserved_tokens: StrictInt = Field(default=0, ge=0)
    max_tokens: StrictInt | None = Field(default=None, ge=0)
    overrun_microusd: StrictInt = Field(default=0, ge=0)
    overrun_tokens: StrictInt = Field(default=0, ge=0)
    deadline_epoch_ms: StrictInt | None = Field(default=None, ge=0)
    exhausted: bool = False
    exhaustion_mode: BudgetExhaustionMode = BudgetExhaustionMode.FAIL_FAST


class AdmissionSummaryHttpResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")
    admission: AdmissionRecord
    status: ExecutionRunStatus = ExecutionRunStatus.ADMITTED
    error_message: str | None = None
    budget_summary: AdmissionBudgetSummaryHttp | None = None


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
    token_id: str | None = Field(default=None, min_length=1)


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
