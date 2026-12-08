"""MongoDB AttemptStateStore persisting atomic fences, gap-free cursors & sealed taints."""

import asyncio
import json
import time
from typing import Any, Literal

from pymongo import ASCENDING, ReturnDocument, WriteConcern
from pymongo.asynchronous.collection import AsyncCollection
from pymongo.asynchronous.database import AsyncDatabase
from pymongo.errors import DuplicateKeyError

from lumora.executions.gateway.adapters.mongo_queries import (
    list_active_tokens_for_execution_mongo,
    list_approvals_for_execution_mongo,
    list_execution_events_mongo,
    record_usage_idempotent_mongo,
    resolve_approval_mongo,
)
from lumora.executions.gateway.control import ControlEnvelope, ControlFrame, ControlPollResponse
from lumora.executions.gateway.errors import AttemptTokenError, GatewayConflictError
from lumora.executions.gateway.ports import (
    ExecutionApprovalRecord,
    StoredApprovalRecord,
    StoredAttemptSession,
)
from lumora.operations.context import RecordedEvent
from lumora.sdk import ApprovalDecision, BudgetReport


class MongoAttemptStateStore:
    """Shared durable MongoDB store for AttemptGateway across API instances & restarts (S-05)."""

    def __init__(self, database: AsyncDatabase[dict[str, Any]]) -> None:
        wc = WriteConcern(w="majority")
        coll = database.get_collection
        self._fences: AsyncCollection[dict[str, Any]] = coll("v4_gateway_fences", write_concern=wc)
        self._sessions = coll("v4_gateway_sessions", write_concern=wc)
        self._control = coll("v4_gateway_control_streams", write_concern=wc)
        self._events = coll("v4_gateway_events", write_concern=wc)
        self._approvals = coll("v4_gateway_approvals", write_concern=wc)

    async def initialize(self) -> None:
        await self._sessions.create_index(
            [("root_execution_id", ASCENDING), ("status", ASCENDING)],
            name="idx_gw_sessions_root_status",
        )
        await self._events.create_index(
            [("token_id", ASCENDING), ("sequence", ASCENDING)],
            unique=True, name="uniq_gw_events_token_seq",
        )
        await self._approvals.create_index(
            [("token_id", ASCENDING), ("approval_id", ASCENDING)],
            unique=True, name="uniq_gw_approvals_token_id",
        )
        await self._approvals.create_index(
            [("execution_id", ASCENDING), ("approval_id", ASCENDING)],
            name="idx_gw_approvals_exec_id",
        )
        await self._approvals.create_index(
            [("root_execution_id", ASCENDING), ("approval_id", ASCENDING)],
            name="idx_gw_approvals_root_id",
        )

    @staticmethod
    def _fence_id(execution_id: str, call_key: str) -> str:
        """Collision-free JSON array fence key preventing delimiter ambiguity."""
        return json.dumps([execution_id, call_key], separators=(",", ":"), ensure_ascii=False)

    async def register_attempt(
        self, session: StoredAttemptSession
    ) -> tuple[StoredAttemptSession, str | None]:
        fid = self._fence_id(session.claims.execution_id, session.claims.call_key)
        attempt = session.claims.attempt
        tid = session.claims.token_id
        # Insert session FIRST so any superseding attempt always sees it if fence advances.
        doc = {
            "_id": tid,
            "root_execution_id": session.claims.root_execution_id,
            "execution_id": session.claims.execution_id,
            "call_key": session.claims.call_key,
            "budget_scope_ids": list(session.claims.budget_scope_ids),
            "status": session.status,
            "event_seq": 0,
            "topup_seq": session.topup_seq,
            "sealed_taints": [],
            "usage_ids": [],
            "usage_reports": [],
            "payload": session.model_dump(mode="json"),
        }
        await self._sessions.insert_one(doc)
        prior_token_id: str | None = None
        try:
            existing = await self._fences.find_one({"_id": fid})
            if existing is None:
                try:
                    await self._fences.insert_one(
                        {
                            "_id": fid,
                            "highest_attempt": attempt,
                            "active_token_id": tid,
                            "terminal": False,
                        }
                    )
                except DuplicateKeyError:
                    existing = await self._fences.find_one({"_id": fid})

            if existing is not None:
                if existing.get("terminal"):
                    raise GatewayConflictError(f"Attempt lineage {fid!r} is already terminal")
                prev_attempt = int(existing["highest_attempt"])
                if attempt <= prev_attempt:
                    raise GatewayConflictError(
                        f"Stale attempt {attempt} <= active attempt {prev_attempt} for {fid!r}"
                    )
                updated_fence = await self._fences.find_one_and_update(
                    {"_id": fid, "terminal": False, "highest_attempt": {"$lt": attempt}},
                    {"$set": {"highest_attempt": attempt, "active_token_id": tid}},
                    return_document=ReturnDocument.BEFORE,
                )
                if updated_fence is None:
                    raise GatewayConflictError(
                        f"Concurrent attempt supersession conflict for {fid!r} attempt {attempt}"
                    )
                prior_token_id = updated_fence.get("active_token_id")
                if isinstance(prior_token_id, str) and prior_token_id:
                    revoke = {
                        "$set": {
                            "status": "revoked",
                            "payload.status": "revoked",
                            "sealed_taints": [],
                        }
                    }
                    await self._sessions.update_one(
                        {"_id": prior_token_id, "status": "active"}, revoke
                    )
                    await self._approvals.update_many(
                        {"token_id": prior_token_id, "payload.decision": None},
                        {"$set": {"attempt_active": False}},
                    )
        except BaseException:
            await self._sessions.update_one(
                {"_id": tid},
                {"$set": {"status": "revoked", "payload.status": "revoked", "sealed_taints": []}},
            )
            raise
        return session.model_copy(deep=True), prior_token_id

    async def get_session(self, token_id: str) -> StoredAttemptSession | None:
        doc = await self._sessions.find_one({"_id": token_id})
        return StoredAttemptSession.model_validate(doc["payload"]) if doc is not None else None

    async def is_active_token(
        self, token_id: str, *, execution_id: str, call_key: str
    ) -> bool:
        fence = await self._fences.find_one({"_id": self._fence_id(execution_id, call_key)})
        if fence is None or fence.get("terminal") or fence.get("active_token_id") != token_id:
            return False
        sess = await self._sessions.find_one({"_id": token_id, "status": "active"}, {"_id": 1})
        return sess is not None

    async def has_active_session_for_root(self, root_execution_id: str) -> bool:
        doc = await self._sessions.find_one(
            {"root_execution_id": root_execution_id, "status": "active"}, {"_id": 1}
        )
        return doc is not None

    async def list_active_tokens_for_execution(
        self, execution_id: str, *, approval_id: str, admission_id: str | None = None,
        tenant_id: str | None = None, principal_id: str | None = None,
    ) -> tuple[str, ...]:
        return await list_active_tokens_for_execution_mongo(
            self._approvals, self._sessions, execution_id=execution_id, approval_id=approval_id,
            is_active_fn=self.is_active_token, admission_id=admission_id,
            tenant_id=tenant_id, principal_id=principal_id,
        )

    async def list_active_sessions_for_scope(
        self, root_execution_id: str, scope_id: str
    ) -> tuple[StoredAttemptSession, ...]:
        cursor = self._sessions.find(
            {
                "root_execution_id": root_execution_id,
                "status": "active",
                "budget_scope_ids": scope_id,
            }
        )
        docs = await cursor.to_list(length=None)
        return tuple(StoredAttemptSession.model_validate(d["payload"]) for d in docs)

    async def set_status(
        self,
        token_id: str,
        status: Literal["completed", "revoked"],
        *,
        mark_terminal: bool = False,
    ) -> StoredAttemptSession | None:
        doc = await self._sessions.find_one_and_update(
            {"_id": token_id},
            {"$set": {"status": status, "payload.status": status, "sealed_taints": []}},
            return_document=ReturnDocument.AFTER,
        )
        if doc is None:
            return None
        await self._approvals.update_many(
            {"token_id": token_id, "payload.decision": None},
            {"$set": {"attempt_active": False}},
        )
        sess = StoredAttemptSession.model_validate(doc["payload"])
        if mark_terminal:
            fid = self._fence_id(sess.claims.execution_id, sess.claims.call_key)
            await self._fences.update_one(
                {"_id": fid, "active_token_id": token_id},
                {"$set": {"terminal": True}},
            )
        return sess

    async def close_lineage(self, *, execution_id: str, call_key: str) -> None:
        fid = self._fence_id(execution_id, call_key)
        await self._fences.update_one(
            {"_id": fid},
            {
                "$set": {"terminal": True},
                "$setOnInsert": {"highest_attempt": 0, "active_token_id": None},
            },
            upsert=True,
        )

    async def find_active_token_for_lineage(
        self, *, execution_id: str, call_key: str, attempt: int
    ) -> str | None:
        filt = {
            "execution_id": execution_id,
            "call_key": call_key,
            "status": "active",
            "payload.claims.attempt": attempt,
        }
        doc = await self._sessions.find_one(filt, projection={"_id": 1})
        return str(doc["_id"]) if doc is not None else None

    async def record_sealed_taint(self, token_id: str, sealed_secret: str) -> None:
        await self._sessions.update_one(
            {"_id": token_id, "status": "active"},
            {"$addToSet": {"sealed_taints": sealed_secret}},
        )

    async def list_sealed_taints(self, token_id: str) -> tuple[str, ...]:
        doc = await self._sessions.find_one({"_id": token_id}, projection={"sealed_taints": 1})
        if doc is None:
            return ()
        return tuple(str(v) for v in doc.get("sealed_taints", ()))

    async def publish_control(
        self, token_id: str, frame: ControlFrame, *, now_epoch_ms: int
    ) -> ControlEnvelope:
        """Atomically append the next contiguous frame in ONE single-document write (gap-free)."""
        exists = await self._sessions.find_one({"_id": token_id}, projection={"_id": 1})
        if exists is None:
            raise AttemptTokenError(f"Unknown AttemptToken session {token_id!r}")
        frame_dict = frame.model_dump(mode="json")
        pipeline = [
            {
                "$set": {
                    "frames": {
                        "$concatArrays": [
                            {"$ifNull": ["$frames", []]},
                            [
                                {
                                    "seq": {"$add": [{"$size": {"$ifNull": ["$frames", []]}}, 1]},
                                    "emitted_at_epoch_ms": now_epoch_ms,
                                    "frame": frame_dict,
                                }
                            ],
                        ]
                    }
                }
            }
        ]
        doc = await self._control.find_one_and_update(
            {"_id": token_id},
            pipeline,
            upsert=True,
            return_document=ReturnDocument.AFTER,
        )
        assert doc is not None
        last = doc["frames"][-1]
        return ControlEnvelope.model_validate(last)

    async def read_control_after(
        self, token_id: str, after_seq: int = 0, *, limit: int = 100
    ) -> ControlPollResponse:
        if isinstance(after_seq, bool) or after_seq < 0:
            raise ValueError("after_seq must be a non-negative integer")
        if isinstance(limit, bool) or limit < 1:
            raise ValueError("limit must be a positive integer")
        doc = await self._control.find_one({"_id": token_id})
        if doc is None:
            return ControlPollResponse(frames=(), next_after_seq=after_seq, has_more=False)
        raw_frames = doc.get("frames", [])
        if after_seq >= len(raw_frames):
            return ControlPollResponse(frames=(), next_after_seq=after_seq, has_more=False)
        end = min(len(raw_frames), after_seq + limit)
        batch = tuple(ControlEnvelope.model_validate(item) for item in raw_frames[after_seq:end])
        return ControlPollResponse(
            frames=batch, next_after_seq=batch[-1].seq, has_more=end < len(raw_frames)
        )

    async def wait_control_after(
        self, token_id: str, after_seq: int = 0, *, wait_seconds: float = 0.0, limit: int = 100
    ) -> ControlPollResponse:
        if wait_seconds < 0:
            raise ValueError("wait_seconds must be non-negative")
        deadline = time.monotonic() + wait_seconds
        while True:
            page = await self.read_control_after(token_id, after_seq, limit=limit)
            if page.frames or time.monotonic() >= deadline:
                return page
            await asyncio.sleep(min(0.02, max(0.001, deadline - time.monotonic())))

    async def append_events(self, token_id: str, events: tuple[RecordedEvent, ...]) -> int:
        if not events:
            doc = await self._sessions.find_one({"_id": token_id}, projection={"event_seq": 1})
            return int(doc["event_seq"]) if doc is not None else 0
        updated = await self._sessions.find_one_and_update(
            {"_id": token_id},
            {"$inc": {"event_seq": len(events)}},
            return_document=ReturnDocument.AFTER,
        )
        if updated is None:
            raise AttemptTokenError(f"Unknown AttemptToken session {token_id!r}")
        end_seq = int(updated["event_seq"])
        start_seq = end_seq - len(events) + 1
        rows = [
            {
                "token_id": token_id,
                "sequence": start_seq + idx,
                "payload": item.model_copy(update={"sequence": start_seq + idx}).model_dump(
                    mode="json"
                ),
            }
            for idx, item in enumerate(events)
        ]
        await self._events.insert_many(rows)
        return end_seq

    async def list_events(self, token_id: str) -> tuple[RecordedEvent, ...]:
        cursor = self._events.find({"token_id": token_id}).sort("sequence", ASCENDING)
        docs = await cursor.to_list(length=None)
        return tuple(RecordedEvent.model_validate(d["payload"]) for d in docs)

    async def list_events_for_execution(
        self, execution_id: str
    ) -> tuple[tuple[str, RecordedEvent, int], ...]:
        return await list_execution_events_mongo(self._sessions, self._events, execution_id)

    async def upsert_approval(
        self, token_id: str, approval: StoredApprovalRecord
    ) -> StoredApprovalRecord:
        sess = await self.get_session(token_id)
        if sess is None:
            raise AttemptTokenError(f"Unknown AttemptToken session {token_id!r}")
        try:
            await self._approvals.insert_one(
                {
                    "token_id": token_id,
                    "execution_id": sess.claims.execution_id,
                    "root_execution_id": sess.claims.root_execution_id,
                    "approval_id": approval.approval_id,
                    "attempt_active": sess.status == "active",
                    "payload": approval.model_dump(mode="json"),
                }
            )
            return approval.model_copy(deep=True)
        except DuplicateKeyError:
            existing_doc = await self._approvals.find_one(
                {"token_id": token_id, "approval_id": approval.approval_id}
            )
            assert existing_doc is not None
            existing = StoredApprovalRecord.model_validate(existing_doc["payload"])
            if existing.request_fingerprint != approval.request_fingerprint:
                raise GatewayConflictError(
                    f"Approval {approval.approval_id!r} already exists with different payload"
                ) from None
            return existing

    async def resolve_approval(
        self,
        token_id: str,
        approval_id: str,
        decision: ApprovalDecision,
        *,
        require_active: bool = False,
    ) -> tuple[StoredApprovalRecord, bool]:
        return await resolve_approval_mongo(
            self._approvals,
            token_id=token_id,
            approval_id=approval_id,
            decision=decision,
            require_active=require_active,
        )

    async def get_approval(
        self, token_id: str, approval_id: str
    ) -> StoredApprovalRecord | None:
        doc = await self._approvals.find_one({"token_id": token_id, "approval_id": approval_id})
        return StoredApprovalRecord.model_validate(doc["payload"]) if doc is not None else None

    async def list_approvals(self, token_id: str) -> tuple[StoredApprovalRecord, ...]:
        docs = await self._approvals.find({"token_id": token_id}).to_list(length=None)
        return tuple(StoredApprovalRecord.model_validate(d["payload"]) for d in docs)

    async def list_approvals_for_execution(
        self, execution_id: str, *, pending_only: bool = False,
        admission_id: str | None = None, tenant_id: str | None = None,
        principal_id: str | None = None,
    ) -> tuple[ExecutionApprovalRecord, ...]:
        return await list_approvals_for_execution_mongo(
            self._approvals, self._sessions, execution_id=execution_id,
            pending_only=pending_only, is_active_fn=self.is_active_token,
            admission_id=admission_id, tenant_id=tenant_id, principal_id=principal_id,
        )

    async def next_topup_seq(self, token_id: str) -> int:
        doc = await self._sessions.find_one_and_update(
            {"_id": token_id},
            {"$inc": {"topup_seq": 1, "payload.topup_seq": 1}},
            return_document=ReturnDocument.AFTER,
        )
        if doc is None:
            raise AttemptTokenError(f"Unknown AttemptToken session {token_id!r}")
        return int(doc["topup_seq"])

    async def record_usage_idempotent(
        self, token_id: str, usage_id: str, report: BudgetReport
    ) -> tuple[StoredAttemptSession, bool]:
        return await record_usage_idempotent_mongo(
            self._sessions, token_id=token_id, usage_id=usage_id, report=report
        )

    async def list_usage_reports(self, token_id: str) -> tuple[BudgetReport, ...]:
        doc = await self._sessions.find_one({"_id": token_id}, projection={"usage_reports": 1})
        rows = () if doc is None else doc.get("usage_reports", ())
        return tuple(BudgetReport.model_validate(r) for r in rows)
