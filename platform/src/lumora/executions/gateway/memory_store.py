"""In-memory AttemptStateStore implementing monotonic attempt fencing & resumable cursors."""

import asyncio
from dataclasses import dataclass
from typing import Literal

from lumora.executions.gateway.control import (
    ControlEnvelope,
    ControlFrame,
    ControlPollResponse,
)
from lumora.executions.gateway.errors import AttemptTokenError, GatewayConflictError
from lumora.executions.gateway.ports import (
    ExecutionApprovalRecord,
    StoredApprovalRecord,
    StoredAttemptSession,
)
from lumora.operations.context import RecordedEvent
from lumora.sdk import ApprovalDecision, BudgetReport


@dataclass
class _AttemptFence:
    highest_attempt: int
    active_token_id: str | None
    terminal: bool = False


class InMemoryAttemptStateStore:
    """Concurrency-safe in-memory AttemptStateStore for pure unit tests."""

    def __init__(self) -> None:
        self._lock = asyncio.Lock()
        self._fences: dict[tuple[str, str], _AttemptFence] = {}
        self._sessions: dict[str, StoredAttemptSession] = {}
        self._sealed_taints: dict[str, list[str]] = {}
        self._frames: dict[str, list[ControlEnvelope]] = {}
        self._events: dict[str, list[RecordedEvent]] = {}
        self._approvals: dict[str, dict[str, StoredApprovalRecord]] = {}
        self._usage_ids: dict[str, set[str]] = {}
        self._usage_reports: dict[str, list[BudgetReport]] = {}
        self._waiters: dict[str, asyncio.Condition] = {}

    def _cond(self, token_id: str) -> asyncio.Condition:
        cond = self._waiters.get(token_id)
        if cond is None:
            cond = asyncio.Condition()
            self._waiters[token_id] = cond
        return cond

    async def register_attempt(
        self, session: StoredAttemptSession
    ) -> tuple[StoredAttemptSession, str | None]:
        key = (session.claims.execution_id, session.claims.call_key)
        prior_token_id: str | None = None
        async with self._lock:
            fence = self._fences.get(key)
            if fence is not None:
                if fence.terminal:
                    raise GatewayConflictError(
                        f"Attempt lineage {key[0]}:{key[1]} is already terminal"
                    )
                if session.claims.attempt <= fence.highest_attempt:
                    raise GatewayConflictError(
                        f"Stale attempt {session.claims.attempt} <= active attempt "
                        f"{fence.highest_attempt} for {key[0]}:{key[1]}"
                    )
                prior_token_id = fence.active_token_id
                if prior_token_id is not None and prior_token_id in self._sessions:
                    prior = self._sessions[prior_token_id]
                    if prior.status == "active":
                        self._sessions[prior_token_id] = prior.model_copy(
                            update={"status": "revoked"}
                        )
                    self._sealed_taints.pop(prior_token_id, None)
            stored = session.model_copy(deep=True)
            tid = stored.claims.token_id
            self._sessions[tid] = stored
            self._sealed_taints.setdefault(tid, [])
            self._frames.setdefault(tid, [])
            self._events.setdefault(tid, [])
            self._approvals.setdefault(tid, {})
            self._usage_ids.setdefault(tid, set())
            self._usage_reports.setdefault(tid, [])
            self._fences[key] = _AttemptFence(
                highest_attempt=stored.claims.attempt,
                active_token_id=tid,
                terminal=False,
            )
            return stored.model_copy(deep=True), prior_token_id

    async def get_session(self, token_id: str) -> StoredAttemptSession | None:
        async with self._lock:
            sess = self._sessions.get(token_id)
            return sess.model_copy(deep=True) if sess is not None else None

    async def is_active_token(
        self, token_id: str, *, execution_id: str, call_key: str
    ) -> bool:
        async with self._lock:
            sess = self._sessions.get(token_id)
            if sess is None or sess.status != "active":
                return False
            fence = self._fences.get((execution_id, call_key))
            return fence is not None and not fence.terminal and fence.active_token_id == token_id

    async def has_active_session_for_root(self, root_execution_id: str) -> bool:
        async with self._lock:
            return any(
                s.status == "active" and s.claims.root_execution_id == root_execution_id
                for s in self._sessions.values()
            )

    def _is_active_locked(self, tid: str, sess: StoredAttemptSession) -> bool:
        if sess.status != "active":
            return False
        fence = self._fences.get((sess.claims.execution_id, sess.claims.call_key))
        return fence is not None and not fence.terminal and fence.active_token_id == tid

    @staticmethod
    def _matches_scope(
        sess: StoredAttemptSession,
        *,
        execution_id: str,
        admission_id: str | None,
        tenant_id: str | None,
        principal_id: str | None,
    ) -> bool:
        c = sess.claims
        if c.execution_id != execution_id and c.root_execution_id != execution_id:
            return False
        if admission_id is not None and str(c.admission_id) != admission_id:
            return False
        if tenant_id is not None and c.tenant_id != tenant_id:
            return False
        return principal_id is None or c.principal_id == principal_id

    async def list_active_tokens_for_execution(
        self,
        execution_id: str,
        *,
        approval_id: str,
        admission_id: str | None = None,
        tenant_id: str | None = None,
        principal_id: str | None = None,
    ) -> tuple[str, ...]:
        async with self._lock:
            matches: list[str] = []
            for tid, sess in self._sessions.items():
                if not self._matches_scope(
                    sess,
                    execution_id=execution_id,
                    admission_id=admission_id,
                    tenant_id=tenant_id,
                    principal_id=principal_id,
                ):
                    continue
                if not self._is_active_locked(tid, sess):
                    continue
                if approval_id in self._approvals.get(tid, {}):
                    matches.append(tid)
            return tuple(matches)

    async def list_active_sessions_for_scope(
        self, root_execution_id: str, scope_id: str
    ) -> tuple[StoredAttemptSession, ...]:
        async with self._lock:
            return tuple(
                sess.model_copy(deep=True)
                for sess in self._sessions.values()
                if sess.status == "active"
                and sess.claims.root_execution_id == root_execution_id
                and scope_id in sess.claims.budget_scope_ids
            )

    async def set_status(
        self,
        token_id: str,
        status: Literal["completed", "revoked"],
        *,
        mark_terminal: bool = False,
    ) -> StoredAttemptSession | None:
        async with self._lock:
            sess = self._sessions.get(token_id)
            if sess is None:
                return None
            updated = sess.model_copy(update={"status": status})
            self._sessions[token_id] = updated
            self._sealed_taints.pop(token_id, None)
            if mark_terminal:
                key = (sess.claims.execution_id, sess.claims.call_key)
                fence = self._fences.get(key)
                if fence is not None and fence.active_token_id == token_id:
                    fence.terminal = True
            return updated.model_copy(deep=True)

    async def close_lineage(self, *, execution_id: str, call_key: str) -> None:
        async with self._lock:
            key = (execution_id, call_key)
            fence = self._fences.get(key)
            if fence is not None:
                fence.terminal = True
            else:
                self._fences[key] = _AttemptFence(
                    highest_attempt=0, active_token_id=None, terminal=True
                )

    async def find_active_token_for_lineage(
        self, *, execution_id: str, call_key: str, attempt: int
    ) -> str | None:
        async with self._lock:
            for tid, sess in self._sessions.items():
                if (
                    sess.status == "active"
                    and sess.claims.execution_id == execution_id
                    and sess.claims.call_key == call_key
                    and sess.claims.attempt == attempt
                ):
                    return tid
            return None

    async def record_sealed_taint(self, token_id: str, sealed_secret: str) -> None:
        async with self._lock:
            if token_id not in self._sessions:
                return
            bucket = self._sealed_taints.setdefault(token_id, [])
            if sealed_secret not in bucket:
                bucket.append(sealed_secret)

    async def list_sealed_taints(self, token_id: str) -> tuple[str, ...]:
        async with self._lock:
            return tuple(self._sealed_taints.get(token_id, ()))

    async def publish_control(
        self, token_id: str, frame: ControlFrame, *, now_epoch_ms: int
    ) -> ControlEnvelope:
        cond = self._cond(token_id)
        async with cond:
            async with self._lock:
                bucket = self._frames.setdefault(token_id, [])
                env = ControlEnvelope(
                    seq=len(bucket) + 1, emitted_at_epoch_ms=now_epoch_ms, frame=frame
                )
                bucket.append(env)
            cond.notify_all()
            return env

    async def read_control_after(
        self, token_id: str, after_seq: int = 0, *, limit: int = 100
    ) -> ControlPollResponse:
        if isinstance(after_seq, bool) or after_seq < 0:
            raise ValueError("after_seq must be a non-negative integer")
        if isinstance(limit, bool) or limit < 1:
            raise ValueError("limit must be a positive integer")
        async with self._lock:
            bucket = self._frames.get(token_id, [])
            if after_seq >= len(bucket):
                return ControlPollResponse(frames=(), next_after_seq=after_seq, has_more=False)
            end = min(len(bucket), after_seq + limit)
            batch = tuple(bucket[after_seq:end])
            return ControlPollResponse(
                frames=batch, next_after_seq=batch[-1].seq, has_more=end < len(bucket)
            )

    async def wait_control_after(
        self, token_id: str, after_seq: int = 0, *, wait_seconds: float = 0.0, limit: int = 100
    ) -> ControlPollResponse:
        if wait_seconds < 0:
            raise ValueError("wait_seconds must be non-negative")
        immediate = await self.read_control_after(token_id, after_seq, limit=limit)
        if immediate.frames or wait_seconds == 0.0:
            return immediate
        cond = self._cond(token_id)
        async with cond:
            immediate = await self.read_control_after(token_id, after_seq, limit=limit)
            if immediate.frames:
                return immediate
            try:
                await asyncio.wait_for(
                    cond.wait_for(lambda: len(self._frames.get(token_id, ())) > after_seq),
                    timeout=wait_seconds,
                )
            except TimeoutError:
                return ControlPollResponse(frames=(), next_after_seq=after_seq, has_more=False)
        return await self.read_control_after(token_id, after_seq, limit=limit)

    async def append_events(self, token_id: str, events: tuple[RecordedEvent, ...]) -> int:
        async with self._lock:
            bucket = self._events.setdefault(token_id, [])
            for item in events:
                bucket.append(item.model_copy(update={"sequence": len(bucket) + 1}))
            return len(bucket)

    async def list_events(self, token_id: str) -> tuple[RecordedEvent, ...]:
        async with self._lock:
            return tuple(self._events.get(token_id, ()))

    async def list_events_for_execution(
        self, execution_id: str
    ) -> tuple[tuple[str, RecordedEvent, int], ...]:
        async with self._lock:
            matching = [
                sess
                for sess in self._sessions.values()
                if sess.claims.execution_id == execution_id
                or sess.claims.root_execution_id == execution_id
            ]
            matching.sort(key=lambda s: (s.created_at_epoch_ms, s.claims.token_id))
            out: list[tuple[str, RecordedEvent, int]] = []
            for sess in matching:
                for ev in self._events.get(sess.claims.token_id, ()):
                    out.append((sess.claims.call_key, ev, sess.created_at_epoch_ms))
            return tuple(out)

    async def upsert_approval(
        self, token_id: str, approval: StoredApprovalRecord
    ) -> StoredApprovalRecord:
        async with self._lock:
            bucket = self._approvals.setdefault(token_id, {})
            existing = bucket.get(approval.approval_id)
            if existing is not None:
                if existing.request_fingerprint != approval.request_fingerprint:
                    raise GatewayConflictError(
                        f"Approval {approval.approval_id!r} already exists with different payload"
                    )
                return existing.model_copy(deep=True)
            stored = approval.model_copy(deep=True)
            bucket[approval.approval_id] = stored
            return stored.model_copy(deep=True)

    async def resolve_approval(
        self,
        token_id: str,
        approval_id: str,
        decision: ApprovalDecision,
        *,
        require_active: bool = False,
    ) -> tuple[StoredApprovalRecord, bool]:
        async with self._lock:
            sess = self._sessions.get(token_id)
            if sess is None:
                raise AttemptTokenError(f"Unknown AttemptToken session {token_id!r}")
            if require_active and not self._is_active_locked(token_id, sess):
                raise GatewayConflictError(
                    f"Attempt {token_id!r} is no longer active; approval {approval_id!r} expired"
                )
            bucket = self._approvals.get(token_id, {})
            existing = bucket.get(approval_id)
            if existing is None:
                raise GatewayConflictError(f"Approval {approval_id!r} not found for attempt")
            if existing.decision is not None:
                if existing.decision == decision:
                    return existing.model_copy(deep=True), False
                raise GatewayConflictError(
                    f"Approval {approval_id!r} is already decided with a conflicting decision"
                )
            updated = existing.model_copy(update={"decision": decision})
            bucket[approval_id] = updated
            return updated.model_copy(deep=True), True

    async def get_approval(
        self, token_id: str, approval_id: str
    ) -> StoredApprovalRecord | None:
        async with self._lock:
            item = self._approvals.get(token_id, {}).get(approval_id)
            return item.model_copy(deep=True) if item is not None else None

    async def list_approvals(self, token_id: str) -> tuple[StoredApprovalRecord, ...]:
        async with self._lock:
            return tuple(
                item.model_copy(deep=True) for item in self._approvals.get(token_id, {}).values()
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
        async with self._lock:
            results: list[ExecutionApprovalRecord] = []
            for tid, sess in self._sessions.items():
                if not self._matches_scope(
                    sess,
                    execution_id=execution_id,
                    admission_id=admission_id,
                    tenant_id=tenant_id,
                    principal_id=principal_id,
                ):
                    continue
                active = self._is_active_locked(tid, sess)
                for item in self._approvals.get(tid, {}).values():
                    rec = ExecutionApprovalRecord.from_session(sess, item, is_active=active)
                    if pending_only and rec.status != "pending":
                        continue
                    results.append(rec)
            return tuple(results)

    async def next_topup_seq(self, token_id: str) -> int:
        async with self._lock:
            sess = self._sessions.get(token_id)
            if sess is None:
                raise AttemptTokenError(f"Unknown AttemptToken session {token_id!r}")
            seq = sess.topup_seq + 1
            self._sessions[token_id] = sess.model_copy(update={"topup_seq": seq})
            return seq

    async def record_usage_idempotent(
        self, token_id: str, usage_id: str, report: BudgetReport
    ) -> tuple[StoredAttemptSession, bool]:
        async with self._lock:
            sess = self._sessions.get(token_id)
            if sess is None:
                raise AttemptTokenError(f"Unknown AttemptToken session {token_id!r}")
            seen = self._usage_ids.setdefault(token_id, set())
            if usage_id in seen:
                return sess.model_copy(deep=True), False
            seen.add(usage_id)
            self._usage_reports.setdefault(token_id, []).append(report)
            updated = sess.model_copy(
                update={
                    "spent_microusd": sess.spent_microusd + int(report.cost_microusd),
                    "spent_tokens": sess.spent_tokens
                    + int(report.input_tokens)
                    + int(report.output_tokens),
                }
            )
            self._sessions[token_id] = updated
            return updated.model_copy(deep=True), True

    async def list_usage_reports(self, token_id: str) -> tuple[BudgetReport, ...]:
        async with self._lock:
            return tuple(self._usage_reports.get(token_id, ()))
