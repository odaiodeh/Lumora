"""Execution-scoped MongoDB query helpers for AttemptGateway approvals & events."""

from collections.abc import Awaitable
from typing import Any, Protocol

from pymongo import ASCENDING, ReturnDocument
from pymongo.asynchronous.collection import AsyncCollection

from lumora.executions.gateway.errors import AttemptTokenError, GatewayConflictError
from lumora.executions.gateway.ports import (
    ExecutionApprovalRecord,
    StoredApprovalRecord,
    StoredAttemptSession,
)
from lumora.operations.context import RecordedEvent
from lumora.sdk import ApprovalDecision, BudgetReport


async def resolve_approval_mongo(
    approvals: AsyncCollection[dict[str, Any]],
    *,
    token_id: str,
    approval_id: str,
    decision: ApprovalDecision,
    require_active: bool,
) -> tuple[StoredApprovalRecord, bool]:
    """Atomically record ONE immutable decision, fencing inactive attempts when required."""
    filt: dict[str, Any] = {
        "token_id": token_id,
        "approval_id": approval_id,
        "payload.decision": None,
    }
    if require_active:
        filt["attempt_active"] = {"$ne": False}
    updated_doc = await approvals.find_one_and_update(
        filt,
        {"$set": {"payload.decision": decision.model_dump(mode="json")}},
        return_document=ReturnDocument.AFTER,
    )
    if updated_doc is not None:
        return StoredApprovalRecord.model_validate(updated_doc["payload"]), True
    existing_doc = await approvals.find_one({"token_id": token_id, "approval_id": approval_id})
    if existing_doc is None:
        raise GatewayConflictError(f"Approval {approval_id!r} not found for attempt")
    existing = StoredApprovalRecord.model_validate(existing_doc["payload"])
    if existing.decision is None and require_active and existing_doc.get("attempt_active") is False:
        raise GatewayConflictError(
            f"Attempt {token_id!r} is no longer active; approval {approval_id!r} expired"
        )
    if existing.decision == decision:
        return existing, False
    raise GatewayConflictError(
        f"Approval {approval_id!r} is already decided with a conflicting decision"
    )


async def list_execution_events_mongo(
    sessions: AsyncCollection[dict[str, Any]],
    events: AsyncCollection[dict[str, Any]],
    execution_id: str,
) -> tuple[tuple[str, RecordedEvent, int], ...]:
    """Return all recorded gateway events for an execution ordered by session & sequence."""
    sess_docs = (
        await sessions.find(
            {"$or": [{"execution_id": execution_id}, {"root_execution_id": execution_id}]}
        )
        .sort([("created_at_epoch_ms", ASCENDING), ("_id", ASCENDING)])
        .to_list(length=None)
    )
    if not sess_docs:
        return ()
    out: list[tuple[str, RecordedEvent, int]] = []
    for sdoc in sess_docs:
        sess = StoredAttemptSession.model_validate(sdoc["payload"])
        ev_docs = (
            await events.find({"token_id": sess.claims.token_id})
            .sort("sequence", ASCENDING)
            .to_list(length=None)
        )
        for edoc in ev_docs:
            out.append(
                (
                    sess.claims.call_key,
                    RecordedEvent.model_validate(edoc["payload"]),
                    sess.created_at_epoch_ms,
                )
            )
    return tuple(out)


class TokenActiveChecker(Protocol):
    """Narrow protocol for checking whether an AttemptToken session is currently active."""

    def __call__(
        self, token_id: str, *, execution_id: str, call_key: str
    ) -> Awaitable[bool]: ...


def _session_matches_authority(
    sess: StoredAttemptSession,
    *,
    admission_id: str | None,
    tenant_id: str | None,
    principal_id: str | None,
) -> bool:
    c = sess.claims
    if admission_id is not None and str(c.admission_id) != admission_id:
        return False
    if tenant_id is not None and c.tenant_id != tenant_id:
        return False
    return principal_id is None or c.principal_id == principal_id


async def list_approvals_for_execution_mongo(
    approvals: AsyncCollection[dict[str, Any]],
    sessions: AsyncCollection[dict[str, Any]],
    *,
    execution_id: str,
    pending_only: bool,
    is_active_fn: TokenActiveChecker,
    admission_id: str | None = None,
    tenant_id: str | None = None,
    principal_id: str | None = None,
) -> tuple[ExecutionApprovalRecord, ...]:
    """Project execution-scoped approvals with expired status for inactive attempts."""
    query: dict[str, Any] = {
        "$or": [{"execution_id": execution_id}, {"root_execution_id": execution_id}]
    }
    if pending_only:
        query["payload.decision"] = None
    docs = await approvals.find(query).to_list(length=None)
    if not docs:
        return ()
    tids = list({str(d["token_id"]) for d in docs})
    sess_docs = await sessions.find({"_id": {"$in": tids}}).to_list(length=None)
    by_tid = {
        str(d["_id"]): StoredAttemptSession.model_validate(d["payload"]) for d in sess_docs
    }
    out: list[ExecutionApprovalRecord] = []
    for doc in docs:
        sess = by_tid.get(str(doc["token_id"]))
        if sess is None or not _session_matches_authority(
            sess, admission_id=admission_id, tenant_id=tenant_id, principal_id=principal_id
        ):
            continue
        active = (
            sess.status == "active"
            and doc.get("attempt_active") is not False
            and await is_active_fn(
                sess.claims.token_id,
                execution_id=sess.claims.execution_id,
                call_key=sess.claims.call_key,
            )
        )
        rec = ExecutionApprovalRecord.from_session(
            sess, StoredApprovalRecord.model_validate(doc["payload"]), is_active=active
        )
        if not pending_only or rec.status == "pending":
            out.append(rec)
    return tuple(out)


async def list_active_tokens_for_execution_mongo(
    approvals: AsyncCollection[dict[str, Any]],
    sessions: AsyncCollection[dict[str, Any]],
    *,
    execution_id: str,
    approval_id: str,
    is_active_fn: TokenActiveChecker,
    admission_id: str | None = None,
    tenant_id: str | None = None,
    principal_id: str | None = None,
) -> tuple[str, ...]:
    """Return active attempt token IDs matching an approval within an authorized admission."""
    docs = await approvals.find(
        {
            "$or": [{"execution_id": execution_id}, {"root_execution_id": execution_id}],
            "approval_id": approval_id,
        },
        {"token_id": 1},
    ).to_list(length=None)
    if not docs:
        return ()
    tids = [str(d["token_id"]) for d in docs]
    sess_docs = await sessions.find({"_id": {"$in": tids}, "status": "active"}).to_list(
        length=None
    )
    active: list[str] = []
    for doc in sess_docs:
        sess = StoredAttemptSession.model_validate(doc["payload"])
        if not _session_matches_authority(
            sess, admission_id=admission_id, tenant_id=tenant_id, principal_id=principal_id
        ):
            continue
        tid = sess.claims.token_id
        if await is_active_fn(
            tid, execution_id=sess.claims.execution_id, call_key=sess.claims.call_key
        ):
            active.append(tid)
    return tuple(active)


async def record_usage_idempotent_mongo(
    sessions: AsyncCollection[dict[str, Any]],
    *,
    token_id: str,
    usage_id: str,
    report: BudgetReport,
) -> tuple[StoredAttemptSession, bool]:
    """Atomically deduplicate usage_id, persist report, and increment spent counters."""
    delta_cost = int(report.cost_microusd)
    delta_toks = int(report.input_tokens) + int(report.output_tokens)
    doc = await sessions.find_one_and_update(
        {"_id": token_id, "usage_ids": {"$ne": usage_id}},
        {
            "$push": {"usage_ids": usage_id, "usage_reports": report.model_dump(mode="json")},
            "$inc": {"payload.spent_microusd": delta_cost, "payload.spent_tokens": delta_toks},
        },
        return_document=ReturnDocument.AFTER,
    )
    if doc is not None:
        return StoredAttemptSession.model_validate(doc["payload"]), True
    existing = await sessions.find_one({"_id": token_id})
    if existing is None:
        raise AttemptTokenError(f"Unknown AttemptToken session {token_id!r}")
    return StoredAttemptSession.model_validate(existing["payload"]), False
