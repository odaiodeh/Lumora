"""Narrow persistence and workflow-credential issuer ports for AttemptGateway (DP9, S-05)."""

from typing import Literal, Protocol
from uuid import UUID

from pydantic import Field, StrictInt

from lumora.executions.gateway.control import ControlEnvelope, ControlFrame, ControlPollResponse
from lumora.executions.gateway.models import WorkflowCredentialResponse
from lumora.executions.gateway.tokens import AttemptTokenClaims
from lumora.operations.context import RecordedEvent
from lumora.sdk import ApprovalDecision, ApprovalRequest, BudgetReport, SdkModel
from lumora.sdk.keys import NonNegStrictInt

type AttemptSessionStatus = Literal["active", "completed", "revoked"]


class StoredAttemptSession(SdkModel):
    """Durable secret-free AttemptGateway session metadata persisted across restarts (S-05)."""

    claims: AttemptTokenClaims
    operation_key: str | None = None
    slot_path: str | None = None
    egress_proxy_required: bool = False
    grant_connection_by_resource: dict[UUID, UUID] = Field(default_factory=dict)
    status: AttemptSessionStatus = "active"
    spent_microusd: NonNegStrictInt = 0
    spent_tokens: NonNegStrictInt = 0
    topup_seq: NonNegStrictInt = 0
    created_at_epoch_ms: StrictInt = Field(default=0, ge=0)


class StoredApprovalRecord(SdkModel):
    """Durable taint-scrubbed mediated HITL approval record with stable raw fingerprint."""

    approval_id: str = Field(min_length=1, max_length=128)
    request_fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")
    request: ApprovalRequest
    decision: ApprovalDecision | None = None


class ExecutionApprovalRecord(SdkModel):
    """Execution-scoped projection of a mediated approval for UI Action Inbox & live inspector."""

    execution_id: str = Field(min_length=1)
    token_id: str = Field(min_length=1)
    call_key: str = Field(min_length=1)
    attempt: int = Field(strict=True, ge=1)
    operation_key: str | None = None
    slot_path: str | None = None
    approval_id: str = Field(min_length=1, max_length=128)
    status: Literal["pending", "decided", "expired"]
    request: ApprovalRequest
    decision: ApprovalDecision | None = None

    @classmethod
    def from_session(
        cls,
        session: StoredAttemptSession,
        record: StoredApprovalRecord,
        *,
        is_active: bool | None = None,
    ) -> ExecutionApprovalRecord:
        active = (session.status == "active") if is_active is None else is_active
        if record.decision is not None:
            status: Literal["pending", "decided", "expired"] = "decided"
        elif active:
            status = "pending"
        else:
            status = "expired"
        return cls(
            execution_id=session.claims.execution_id,
            token_id=session.claims.token_id,
            call_key=session.claims.call_key,
            attempt=session.claims.attempt,
            operation_key=session.operation_key,
            slot_path=session.slot_path,
            approval_id=record.approval_id,
            status=status,
            request=record.request.model_copy(deep=True),
            decision=record.decision.model_copy(deep=True) if record.decision is not None else None,
        )


class AttemptStateStore(Protocol):
    """Shared durable store for active-attempt fencing, control frames, events, and approvals."""

    async def register_attempt(
        self, session: StoredAttemptSession
    ) -> tuple[StoredAttemptSession, str | None]: ...

    async def get_session(self, token_id: str) -> StoredAttemptSession | None: ...

    async def is_active_token(
        self, token_id: str, *, execution_id: str, call_key: str
    ) -> bool: ...

    async def has_active_session_for_root(self, root_execution_id: str) -> bool: ...

    async def list_active_tokens_for_execution(
        self,
        execution_id: str,
        *,
        approval_id: str,
        admission_id: str | None = None,
        tenant_id: str | None = None,
        principal_id: str | None = None,
    ) -> tuple[str, ...]: ...

    async def list_active_sessions_for_scope(
        self, root_execution_id: str, scope_id: str
    ) -> tuple[StoredAttemptSession, ...]: ...

    async def set_status(
        self,
        token_id: str,
        status: Literal["completed", "revoked"],
        *,
        mark_terminal: bool = False,
    ) -> StoredAttemptSession | None: ...

    async def close_lineage(self, *, execution_id: str, call_key: str) -> None: ...

    async def find_active_token_for_lineage(
        self, *, execution_id: str, call_key: str, attempt: int
    ) -> str | None: ...

    async def record_sealed_taint(self, token_id: str, sealed_secret: str) -> None: ...

    async def list_sealed_taints(self, token_id: str) -> tuple[str, ...]: ...

    async def publish_control(
        self, token_id: str, frame: ControlFrame, *, now_epoch_ms: int
    ) -> ControlEnvelope: ...

    async def read_control_after(
        self, token_id: str, after_seq: int = 0, *, limit: int = 100
    ) -> ControlPollResponse: ...

    async def wait_control_after(
        self, token_id: str, after_seq: int = 0, *, wait_seconds: float = 0.0, limit: int = 100
    ) -> ControlPollResponse: ...

    async def append_events(
        self, token_id: str, events: tuple[RecordedEvent, ...]
    ) -> int: ...

    async def list_events(self, token_id: str) -> tuple[RecordedEvent, ...]: ...

    async def list_events_for_execution(
        self, execution_id: str
    ) -> tuple[tuple[str, RecordedEvent, int], ...]: ...

    async def upsert_approval(
        self, token_id: str, approval: StoredApprovalRecord
    ) -> StoredApprovalRecord: ...

    async def resolve_approval(
        self,
        token_id: str,
        approval_id: str,
        decision: ApprovalDecision,
        *,
        require_active: bool = False,
    ) -> tuple[StoredApprovalRecord, bool]: ...

    async def get_approval(
        self, token_id: str, approval_id: str
    ) -> StoredApprovalRecord | None: ...

    async def list_approvals(self, token_id: str) -> tuple[StoredApprovalRecord, ...]: ...

    async def list_approvals_for_execution(
        self,
        execution_id: str,
        *,
        pending_only: bool = False,
        admission_id: str | None = None,
        tenant_id: str | None = None,
        principal_id: str | None = None,
    ) -> tuple[ExecutionApprovalRecord, ...]: ...

    async def next_topup_seq(self, token_id: str) -> int: ...

    async def record_usage_idempotent(
        self, token_id: str, usage_id: str, report: BudgetReport
    ) -> tuple[StoredAttemptSession, bool]: ...

    async def list_usage_reports(self, token_id: str) -> tuple[BudgetReport, ...]: ...


class WorkflowCredentialIssuerPort(Protocol):
    """Owning-service adapter issuing real verifiable root-scoped workflow credentials (S-05)."""

    async def issue_for_attempt(
        self,
        *,
        purpose: str,
        root_execution_id: str,
        execution_id: str,
        tenant_id: str,
        principal_id: str,
        program_owner_id: str,
        exp_epoch_seconds: int,
        allowed_resource_ids: tuple[UUID, ...] = (),
    ) -> WorkflowCredentialResponse: ...
