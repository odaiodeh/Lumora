"""Durable local ApprovalHandler bridging Mediation.FULL waits to AttemptStateStore (DP9)."""

import asyncio
import secrets
from collections.abc import Callable

from lumora.admissions.models import AdmissionRecord
from lumora.budgets.deadlines import clamp_token_exp_epoch_seconds
from lumora.budgets.errors import DeadlineExceededError
from lumora.executions.gateway.control import ApprovalFrame, CancelFrame
from lumora.executions.gateway.events_handler import approval_fingerprint
from lumora.executions.gateway.ports import (
    AttemptStateStore,
    StoredApprovalRecord,
    StoredAttemptSession,
)
from lumora.executions.gateway.tokens import AttemptTokenClaims
from lumora.sdk import ApprovalDecision, ApprovalRequest, CallInfo

_DEFAULT_WAIT_SLICE_SECONDS = 0.25
_DEFAULT_SESSION_TTL_SECONDS = 3_600


class GatewayLocalApprovalHandler:
    """Routes local in-process Mediation.FULL approval requests through AttemptStateStore."""

    def __init__(
        self,
        *,
        state_store: AttemptStateStore,
        record: AdmissionRecord,
        clock_ms: Callable[[], int],
        poll_slice_seconds: float = _DEFAULT_WAIT_SLICE_SECONDS,
        call_key: str | None = None,
        attempt: int = 1,
        operation_key: str | None = None,
    ) -> None:
        self._state = state_store
        self._record = record
        self._clock_ms = clock_ms
        self._poll_slice = max(0.05, poll_slice_seconds)
        self._call_key = call_key
        self._attempt = attempt
        self._operation_key = operation_key
        self._seq = 0

    def bind_attempt(
        self, call: CallInfo, *, operation_key: str
    ) -> GatewayLocalApprovalHandler:
        """Bind exact occurrence call_key, attempt, and operation_key for this attempt."""
        return GatewayLocalApprovalHandler(
            state_store=self._state,
            record=self._record,
            clock_ms=self._clock_ms,
            poll_slice_seconds=self._poll_slice,
            call_key=call.call_key,
            attempt=call.attempt,
            operation_key=operation_key,
        )

    async def __call__(self, request: ApprovalRequest) -> ApprovalDecision:
        now_ms = self._clock_ms()
        deadline_ms = (
            self._record.budget.deadline_epoch_ms if self._record.budget is not None else None
        )
        now_sec = now_ms // 1000
        if deadline_ms is not None and deadline_ms <= now_ms:
            return ApprovalDecision(
                approved=False, reason="Approval wait exceeded execution deadline"
            )
        try:
            exp_sec = clamp_token_exp_epoch_seconds(
                now_sec + _DEFAULT_SESSION_TTL_SECONDS,
                deadline_epoch_ms=deadline_ms,
            )
        except DeadlineExceededError:
            return ApprovalDecision(
                approved=False, reason="Approval wait exceeded execution deadline"
            )
        self._seq += 1
        token_id = f"local_{secrets.token_urlsafe(16)}"
        base_call = self._call_key or f"local_approval:{request.idempotency_key or request.action}"
        call_key = f"{base_call}:apr:{self._seq}"
        op_key = self._operation_key or request.action
        approval_id = f"apr_{secrets.token_urlsafe(12)}"
        claims = AttemptTokenClaims(
            token_id=token_id,
            root_execution_id=self._record.root_execution_id,
            execution_id=self._record.execution_id,
            admission_id=self._record.admission_id,
            tenant_id=self._record.tenant_id,
            principal_id=self._record.principal_id,
            program_owner_id=self._record.program_owner_id,
            call_key=call_key,
            attempt=self._attempt,
            placement=self._record.placement,
            operation_key=op_key,
            budget_scope_ids=(
                self._record.budget.scope_ids if self._record.budget is not None else ()
            ),
            iat=now_ms // 1000,
            exp=exp_sec,
        )
        session = StoredAttemptSession(
            claims=claims,
            operation_key=op_key,
            status="active",
            created_at_epoch_ms=now_ms,
        )
        await self._state.register_attempt(session)
        await self._state.upsert_approval(
            token_id,
            StoredApprovalRecord(
                approval_id=approval_id,
                request_fingerprint=approval_fingerprint(request),
                request=request.model_copy(deep=True),
            ),
        )
        after_seq = 0
        try:
            while True:
                wait_s = self._poll_slice
                if deadline_ms is not None:
                    remaining_ms = deadline_ms - self._clock_ms()
                    if remaining_ms <= 0:
                        return ApprovalDecision(
                            approved=False,
                            reason="Approval wait exceeded execution deadline",
                        )
                    wait_s = min(wait_s, max(0.05, remaining_ms / 1000.0))
                poll = await self._state.wait_control_after(
                    token_id, after_seq, wait_seconds=wait_s, limit=50
                )
                after_seq = poll.next_after_seq
                for env in poll.frames:
                    frame = env.frame
                    if isinstance(frame, ApprovalFrame) and frame.approval_id == approval_id:
                        return frame.decision
                    if isinstance(frame, CancelFrame):
                        return ApprovalDecision(
                            approved=False,
                            reason=frame.reason or "Approval cancelled",
                        )
        finally:
            await asyncio.shield(
                self._state.set_status(token_id, "completed", mark_terminal=False)
            )
