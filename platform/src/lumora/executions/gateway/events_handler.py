"""Scrubbed event ingestion and idempotent approval handler for AttemptGateway (DP9, S-05)."""

import hashlib
import json
import secrets
from collections.abc import Callable
from typing import Literal

from lumora.admissions.models import AdmissionRecord
from lumora.budgets.deadlines import clamp_token_exp_epoch_seconds
from lumora.budgets.errors import DeadlineExceededError
from lumora.executions.gateway.control import ApprovalFrame, CancelFrame
from lumora.executions.gateway.errors import GatewayAccessDeniedError, GatewayConflictError
from lumora.executions.gateway.models import (
    ApprovalSubmissionResponse,
    EmitEventsRequest,
    EmitEventsResponse,
    RequestApprovalHttp,
)
from lumora.executions.gateway.ports import (
    AttemptStateStore,
    ExecutionApprovalRecord,
    StoredApprovalRecord,
    StoredAttemptSession,
)
from lumora.executions.gateway.tokens import AttemptTokenClaims
from lumora.operations.context import RecordedEvent
from lumora.operations.taint import TaintRedactor
from lumora.sdk import ApprovalDecision, ApprovalRequest

_STEP_APPROVAL_TTL_SECONDS = 3_600


def step_approval_identity(
    *,
    execution_id: str,
    slot_path: str,
    call_key: str,
    attempt: int,
    operation_key: str,
) -> tuple[str, str, str]:
    """Deterministic (approval_id, token_id, idempotency_key) bound to exact step attempt."""
    canonical = json.dumps(
        [execution_id, slot_path, call_key, attempt, operation_key],
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")
    digest = hashlib.sha256(canonical).hexdigest()[:24]
    approval_id = f"step_{digest}"
    token_id = f"apr_sess_{digest}"
    idem_key = f"{execution_id}:{slot_path}:{call_key}:a{attempt}"
    return approval_id, token_id, idem_key


def approval_fingerprint(request: ApprovalRequest) -> str:
    """Stable SHA-256 fingerprint of raw ApprovalRequest before secret scrubbing."""
    encoded = json.dumps(
        request.model_dump(mode="json"),
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


class GatewayEventsAndApprovalsHandler:
    """Persists taint-scrubbed attempt events and approval requests via AttemptStateStore."""

    def __init__(
        self,
        *,
        state_store: AttemptStateStore,
        clock_ms: Callable[[], int],
    ) -> None:
        self._state = state_store
        self._clock_ms = clock_ms

    async def emit_events(
        self,
        session: StoredAttemptSession,
        redactor: TaintRedactor,
        request: EmitEventsRequest,
    ) -> EmitEventsResponse:
        scrubbed: list[RecordedEvent] = []
        for idx, item in enumerate(request.events, start=1):
            clean_type = redactor.redact_text(item.event_type)
            clean_payload = redactor.redact_json(dict(item.payload))
            payload_dict = (
                clean_payload if isinstance(clean_payload, dict) else {"value": clean_payload}
            )
            scrubbed.append(
                RecordedEvent(
                    sequence=idx,
                    event_type=clean_type,
                    delivery=item.delivery,
                    payload=payload_dict,
                )
            )
        total = await self._state.append_events(session.claims.token_id, tuple(scrubbed))
        return EmitEventsResponse(accepted=len(scrubbed), total_recorded=total)

    async def request_approval(
        self,
        session: StoredAttemptSession,
        redactor: TaintRedactor,
        request: RequestApprovalHttp,
    ) -> ApprovalSubmissionResponse:
        raw_fingerprint = approval_fingerprint(request.request)
        raw_approval_id = request.approval_id or f"apr_{secrets.token_urlsafe(12)}"
        clean_id = redactor.redact_text(raw_approval_id)
        clean_args = redactor.redact_json(request.request.arguments)
        scrubbed_req = request.request.model_copy(
            update={
                "action": redactor.redact_text(request.request.action),
                "summary": redactor.redact_text(request.request.summary),
                "arguments": clean_args if isinstance(clean_args, dict) else {},
                "idempotency_key": (
                    redactor.redact_text(request.request.idempotency_key)
                    if request.request.idempotency_key is not None
                    else None
                ),
            }
        )
        stored = await self._state.upsert_approval(
            session.claims.token_id,
            StoredApprovalRecord(
                approval_id=clean_id,
                request_fingerprint=raw_fingerprint,
                request=scrubbed_req,
            ),
        )
        return ApprovalSubmissionResponse(
            approval_id=stored.approval_id,
            status="decided" if stored.decision is not None else "pending",
            decision=stored.decision,
        )

    async def resolve_approval(
        self,
        token_id: str,
        approval_id: str,
        decision: ApprovalDecision,
        *,
        require_active: bool = False,
    ) -> StoredApprovalRecord:
        updated, newly_decided = await self._state.resolve_approval(
            token_id, approval_id, decision, require_active=require_active
        )
        should_publish = newly_decided
        if not should_publish:
            poll = await self._state.read_control_after(token_id, 0, limit=1000)
            already = any(
                isinstance(env.frame, ApprovalFrame) and env.frame.approval_id == approval_id
                for env in poll.frames
            )
            should_publish = not already
        if should_publish:
            await self._state.publish_control(
                token_id,
                ApprovalFrame(approval_id=approval_id, decision=decision),
                now_epoch_ms=self._clock_ms(),
            )
        return updated

    async def resolve_approval_for_execution(
        self,
        execution_id: str,
        approval_id: str,
        decision: ApprovalDecision,
        *,
        token_id: str | None = None,
        admission_id: str | None = None,
        tenant_id: str | None = None,
        principal_id: str | None = None,
    ) -> StoredApprovalRecord:
        if token_id is not None:
            session = await self._state.get_session(token_id)
            if (
                session is None
                or (
                    session.claims.execution_id != execution_id
                    and session.claims.root_execution_id != execution_id
                )
                or (admission_id is not None and str(session.claims.admission_id) != admission_id)
                or (tenant_id is not None and session.claims.tenant_id != tenant_id)
                or (principal_id is not None and session.claims.principal_id != principal_id)
            ):
                raise GatewayAccessDeniedError(
                    f"Attempt {token_id!r} does not belong to authorized execution {execution_id!r}"
                )
            return await self.resolve_approval(
                token_id, approval_id, decision, require_active=True
            )
        active_tokens = await self._state.list_active_tokens_for_execution(
            execution_id,
            approval_id=approval_id,
            admission_id=admission_id,
            tenant_id=tenant_id,
            principal_id=principal_id,
        )
        if not active_tokens:
            raise GatewayAccessDeniedError(
                f"No active approval {approval_id!r} found for execution {execution_id!r}"
            )
        if len(active_tokens) > 1:
            raise GatewayConflictError(
                f"Ambiguous approval_id {approval_id!r} across {len(active_tokens)} active "
                "attempts; supply token_id"
            )
        return await self.resolve_approval(
            active_tokens[0], approval_id, decision, require_active=True
        )

    async def list_approvals_for_execution(
        self,
        execution_id: str,
        *,
        pending_only: bool = False,
        admission_id: str | None = None,
        tenant_id: str | None = None,
        principal_id: str | None = None,
    ) -> tuple[ExecutionApprovalRecord, ...]:
        return await self._state.list_approvals_for_execution(
            execution_id,
            pending_only=pending_only,
            admission_id=admission_id,
            tenant_id=tenant_id,
            principal_id=principal_id,
        )

    async def has_approved_step(
        self,
        *,
        execution_id: str,
        slot_path: str,
        call_key: str,
        attempt: int,
        operation_key: str,
    ) -> bool:
        """Verify an immutable approved decision exists for exact (exec, slot, call, attempt)."""
        approval_id, token_id, idem_key = step_approval_identity(
            execution_id=execution_id,
            slot_path=slot_path,
            call_key=call_key,
            attempt=attempt,
            operation_key=operation_key,
        )
        stored = await self._state.get_approval(token_id, approval_id)
        if stored is None or stored.decision is None or not stored.decision.approved:
            return False
        return (
            stored.request.idempotency_key == idem_key
            and stored.request.action == f"operation:{operation_key}"
            and stored.request.arguments.get("slot_path") == slot_path
            and stored.request.arguments.get("attempt") == attempt
        )

    async def ensure_step_approval(
        self,
        record: AdmissionRecord,
        *,
        execution_id: str,
        slot_path: str,
        call_key: str,
        attempt: int,
        operation_key: str,
    ) -> tuple[Literal["approved", "denied", "pending"], str | None]:
        """Idempotently persist or inspect an attempt-scoped step approval record."""
        approval_id, token_id, idem_key = step_approval_identity(
            execution_id=execution_id,
            slot_path=slot_path,
            call_key=call_key,
            attempt=attempt,
            operation_key=operation_key,
        )
        existing = await self._state.get_approval(token_id, approval_id)
        if existing is not None:
            if existing.decision is not None:
                await self._state.set_status(token_id, "completed", mark_terminal=False)
                if existing.decision.approved:
                    return "approved", None
                return "denied", existing.decision.reason or "Approval denied"
            sess = await self._state.get_session(token_id)
            if sess is not None and sess.status == "active":
                return "pending", approval_id
        now_ms = self._clock_ms()
        deadline_ms = record.budget.deadline_epoch_ms if record.budget is not None else None
        if deadline_ms is not None and deadline_ms <= now_ms:
            return "denied", "Approval wait exceeded execution deadline"
        try:
            exp_sec = clamp_token_exp_epoch_seconds(
                (now_ms // 1000) + _STEP_APPROVAL_TTL_SECONDS,
                deadline_epoch_ms=deadline_ms,
            )
        except DeadlineExceededError:
            return "denied", "Approval wait exceeded execution deadline"
        req = ApprovalRequest(
            action=f"operation:{operation_key}",
            summary=f"Approve execution of {operation_key} (attempt {attempt})",
            arguments={
                "operation_key": operation_key,
                "call_key": call_key,
                "slot_path": slot_path,
                "attempt": attempt,
            },
            idempotency_key=idem_key,
        )
        claims = AttemptTokenClaims(
            token_id=token_id,
            root_execution_id=record.root_execution_id,
            execution_id=execution_id,
            admission_id=record.admission_id,
            tenant_id=record.tenant_id,
            principal_id=record.principal_id,
            program_owner_id=record.program_owner_id,
            call_key=f"{call_key}:approval:a{attempt}",
            attempt=attempt,
            placement=record.placement,
            operation_key=operation_key,
            budget_scope_ids=(record.budget.scope_ids if record.budget is not None else ()),
            iat=now_ms // 1000,
            exp=exp_sec,
        )
        session = StoredAttemptSession(
            claims=claims,
            operation_key=operation_key,
            slot_path=slot_path,
            status="active",
            created_at_epoch_ms=now_ms,
        )
        if await self._state.get_session(token_id) is None:
            await self._state.register_attempt(session)
        stored = await self._state.upsert_approval(
            token_id,
            StoredApprovalRecord(
                approval_id=approval_id,
                request_fingerprint=approval_fingerprint(req),
                request=req,
            ),
        )
        if stored.decision is not None:
            await self._state.set_status(token_id, "completed", mark_terminal=False)
            if stored.decision.approved:
                return "approved", None
            return "denied", stored.decision.reason
        return "pending", approval_id

    async def poll_step_approval(
        self,
        *,
        execution_id: str,
        slot_path: str,
        call_key: str,
        attempt: int,
        operation_key: str,
        wait_seconds: float = 2.0,
    ) -> tuple[Literal["approved", "denied", "pending"], str | None]:
        """Short bounded poll for an attempt-scoped step approval (worker-loss resilient)."""
        approval_id, token_id, _ = step_approval_identity(
            execution_id=execution_id,
            slot_path=slot_path,
            call_key=call_key,
            attempt=attempt,
            operation_key=operation_key,
        )
        stored = await self._state.get_approval(token_id, approval_id)
        if stored is not None and stored.decision is not None:
            await self._state.set_status(token_id, "completed", mark_terminal=False)
            if stored.decision.approved:
                return "approved", None
            return "denied", stored.decision.reason
        poll = await self._state.wait_control_after(
            token_id, 0, wait_seconds=max(0.0, wait_seconds), limit=50
        )
        for env in poll.frames:
            frame = env.frame
            if isinstance(frame, ApprovalFrame) and frame.approval_id == approval_id:
                await self._state.set_status(token_id, "completed", mark_terminal=False)
                return (
                    ("approved", None)
                    if frame.decision.approved
                    else ("denied", frame.decision.reason or "Approval denied")
                )
            if isinstance(frame, CancelFrame):
                await self._state.set_status(token_id, "completed", mark_terminal=False)
                return "denied", frame.reason or "Approval cancelled"
        stored = await self._state.get_approval(token_id, approval_id)
        if stored is not None and stored.decision is not None:
            await self._state.set_status(token_id, "completed", mark_terminal=False)
            if stored.decision.approved:
                return "approved", None
            return "denied", stored.decision.reason
        return "pending", approval_id

    async def close_step_approval(
        self,
        *,
        execution_id: str,
        slot_path: str,
        call_key: str,
        attempt: int,
        operation_key: str,
        reason: str = "approval_wait_closed",
    ) -> None:
        """Revoke an active synthetic step approval session on cancel or deadline expiry."""
        _, token_id, _ = step_approval_identity(
            execution_id=execution_id,
            slot_path=slot_path,
            call_key=call_key,
            attempt=attempt,
            operation_key=operation_key,
        )
        sess = await self._state.get_session(token_id)
        if sess is not None and sess.status == "active":
            await self._state.publish_control(
                token_id,
                CancelFrame(reason=reason),
                now_epoch_ms=self._clock_ms(),
            )
            await self._state.set_status(token_id, "revoked", mark_terminal=False)
