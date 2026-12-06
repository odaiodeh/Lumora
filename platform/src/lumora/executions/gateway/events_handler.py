"""Scrubbed event ingestion and idempotent approval handler for AttemptGateway (DP9, S-05)."""

import hashlib
import json
import secrets
from collections.abc import Callable

from lumora.executions.gateway.control import ApprovalFrame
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
from lumora.operations.context import RecordedEvent
from lumora.operations.taint import TaintRedactor
from lumora.sdk import ApprovalDecision, ApprovalRequest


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
    ) -> StoredApprovalRecord:
        if token_id is not None:
            session = await self._state.get_session(token_id)
            if session is None or session.claims.execution_id != execution_id:
                raise GatewayAccessDeniedError(
                    f"Attempt {token_id!r} does not belong to execution {execution_id!r}"
                )
            return await self.resolve_approval(
                token_id, approval_id, decision, require_active=True
            )
        active_tokens = await self._state.list_active_tokens_for_execution(
            execution_id, approval_id=approval_id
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
        self, execution_id: str, *, pending_only: bool = False
    ) -> tuple[ExecutionApprovalRecord, ...]:
        return await self._state.list_approvals_for_execution(
            execution_id, pending_only=pending_only
        )
