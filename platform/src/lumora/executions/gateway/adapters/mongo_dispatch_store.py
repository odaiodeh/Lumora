"""Durable cross-process MongoDB AttemptDispatchStore shared by API and Temporal workers."""

from typing import Any
from uuid import UUID

from pymongo import ReturnDocument
from pymongo.asynchronous.database import AsyncDatabase
from pymongo.errors import DuplicateKeyError
from runengine.invocation.envelope import AttemptOrigin

from lumora.executions.gateway.adapters.dispatch_store import (
    AttemptDispatchKey,
    AttemptDispatchRegistration,
    ResolvedDispatchLease,
)
from lumora.executions.gateway.errors import GatewayAccessDeniedError, GatewayConflictError

_COLLECTION = "attempt_dispatch_registrations"


def _dispatch_doc_id(key: AttemptDispatchKey) -> str:
    base = f"exact:{key.namespace}:{key.workflow_id}:{key.run_id}:{key.generation}"
    return f"{base}:act:{key.activity_id}" if key.activity_id is not None else base


def _workflow_doc_id(namespace: str, workflow_id: str) -> str:
    return f"wf:{namespace}:{workflow_id}"


def _step_doc_id(namespace: str, workflow_id: str, lease_id: str) -> str:
    return f"step:{namespace}:{workflow_id}:{lease_id}"


def _encode_registration(reg: AttemptDispatchRegistration) -> dict[str, Any]:
    return {
        "execution_id": reg.execution_id,
        "call_key": reg.call_key,
        "admission_id": reg.admission_id,
        "slot_path": reg.slot_path,
        "operation_key": reg.operation_key,
        "lumora_attempt": reg.lumora_attempt,
        "allowed_resource_ids": (
            [str(rid) for rid in reg.allowed_resource_ids]
            if reg.allowed_resource_ids is not None
            else None
        ),
        "budget_scope_ids": (
            list(reg.budget_scope_ids) if reg.budget_scope_ids is not None else None
        ),
        "reconcile_of_call_key": reg.reconcile_of_call_key,
        "effective_placement": reg.effective_placement,
        "remote_target": reg.remote_target,
        "deadline_epoch_ms": reg.deadline_epoch_ms,
        "gateway_url": reg.gateway_url,
        "mint_envelope": reg.mint_envelope,
    }


def _decode_registration(data: dict[str, Any]) -> AttemptDispatchRegistration:
    raw_rids = data.get("allowed_resource_ids")
    raw_scopes = data.get("budget_scope_ids")
    return AttemptDispatchRegistration(
        execution_id=str(data["execution_id"]),
        call_key=str(data["call_key"]),
        admission_id=data.get("admission_id"),
        slot_path=data.get("slot_path"),
        operation_key=data.get("operation_key"),
        lumora_attempt=data.get("lumora_attempt"),
        allowed_resource_ids=tuple(UUID(r) for r in raw_rids) if raw_rids is not None else None,
        budget_scope_ids=tuple(str(s) for s in raw_scopes) if raw_scopes is not None else None,
        reconcile_of_call_key=data.get("reconcile_of_call_key"),
        effective_placement=data.get("effective_placement"),
        remote_target=bool(data.get("remote_target", False)),
        deadline_epoch_ms=data.get("deadline_epoch_ms"),
        gateway_url=data.get("gateway_url"),
        mint_envelope=bool(data.get("mint_envelope", True)),
    )


class MongoAttemptDispatchStore:
    """Atomic, fenced MongoDB store sharing RE-09 dispatch registrations across API & workers."""

    def __init__(self, database: AsyncDatabase[dict[str, Any]]) -> None:
        self._col = database[_COLLECTION]

    async def initialize(self) -> None:
        await self._col.create_index([("namespace", 1), ("workflow_id", 1)])
        await self._col.create_index(
            [("namespace", 1), ("workflow_id", 1), ("env_id", 1), ("kind", 1), ("state", 1)],
            unique=True,
            partialFilterExpression={"kind": "step", "state": "pending"},
            name="uniq_pending_step_per_env",
        )

    async def register_dispatch(
        self, key: AttemptDispatchKey, registration: AttemptDispatchRegistration
    ) -> None:
        doc = {
            "_id": _dispatch_doc_id(key),
            "kind": "exact",
            "namespace": key.namespace,
            "workflow_id": key.workflow_id,
            "run_id": key.run_id,
            "generation": key.generation,
            "activity_id": key.activity_id,
            "registration": _encode_registration(registration),
            "last_token_id": None,
        }
        try:
            await self._col.insert_one(doc)
        except DuplicateKeyError:
            raise GatewayConflictError(
                f"Duplicate active AttemptEnvelope registration for dispatch key {key!r}"
            ) from None

    async def register_pending_workflow(
        self, *, namespace: str, workflow_id: str, registration: AttemptDispatchRegistration
    ) -> None:
        doc_id = _workflow_doc_id(namespace, workflow_id)
        doc = {
            "_id": doc_id,
            "kind": "workflow",
            "state": "pending",
            "namespace": namespace,
            "workflow_id": workflow_id,
            "claimed_run_id": None,
            "claimed_generation": None,
            "registration": _encode_registration(registration),
            "last_token_id": None,
        }
        try:
            await self._col.insert_one(doc)
        except DuplicateKeyError:
            existing = await self._col.find_one({"_id": doc_id})
            if (
                existing is not None
                and _decode_registration(existing["registration"]) == registration
            ):
                return
            raise GatewayConflictError(
                f"Duplicate pending workflow registration for {(namespace, workflow_id)!r}"
            ) from None

    async def register_pending_step(
        self,
        *,
        namespace: str,
        workflow_id: str,
        lease_id: str,
        registration: AttemptDispatchRegistration,
        env_id: str | None = None,
    ) -> None:
        doc_id = _step_doc_id(namespace, workflow_id, lease_id)
        doc = {
            "_id": doc_id,
            "kind": "step",
            "state": "pending",
            "namespace": namespace,
            "workflow_id": workflow_id,
            "lease_id": lease_id,
            "env_id": env_id,
            "claimed_run_id": None,
            "claimed_generation": None,
            "claimed_activity_id": None,
            "claim_version": 0,
            "registration": _encode_registration(registration),
            "last_token_id": None,
        }
        try:
            await self._col.insert_one(doc)
        except DuplicateKeyError:
            existing = await self._col.find_one({"_id": doc_id})
            if (
                existing is not None
                and existing.get("env_id") == env_id
                and _decode_registration(existing["registration"]) == registration
            ):
                return
            raise GatewayConflictError(
                f"Duplicate or concurrent pending step lease {lease_id!r} for "
                f"{(namespace, workflow_id)!r} (env_id={env_id!r})"
            ) from None

    async def has_step_lease(
        self, *, namespace: str, workflow_id: str, lease_id: str
    ) -> bool:
        doc = await self._col.find_one(
            {"_id": _step_doc_id(namespace, workflow_id, lease_id)}, projection={"_id": 1}
        )
        return doc is not None

    async def get_workflow_generation(
        self, *, namespace: str, workflow_id: str
    ) -> str | None:
        doc = await self._col.find_one(
            {"_id": _workflow_doc_id(namespace, workflow_id), "state": "claimed"},
            projection={"claimed_generation": 1},
        )
        return str(doc["claimed_generation"]) if doc and doc.get("claimed_generation") else None

    async def _claim_or_match_workflow(
        self, origin: AttemptOrigin
    ) -> AttemptDispatchRegistration:
        wf_id = _workflow_doc_id(origin.namespace, origin.workflow_id)
        claimed = await self._col.find_one_and_update(
            {"_id": wf_id, "state": "pending"},
            {
                "$set": {
                    "state": "claimed",
                    "claimed_run_id": origin.run_id,
                    "claimed_generation": origin.generation,
                }
            },
            return_document=ReturnDocument.AFTER,
        )
        if claimed is not None:
            return _decode_registration(claimed["registration"])
        existing_wf = await self._col.find_one(
            {
                "_id": wf_id,
                "state": "claimed",
                "claimed_run_id": origin.run_id,
                "claimed_generation": origin.generation,
            }
        )
        if existing_wf is not None:
            return _decode_registration(existing_wf["registration"])
        raise GatewayAccessDeniedError(
            f"No admitted Lumora dispatch registered for origin "
            f"({origin.namespace!r}, {origin.workflow_id!r}, {origin.run_id!r}, "
            f"gen={origin.generation!r})"
        )

    async def _claim_or_match_step(
        self, key: AttemptDispatchKey, origin: AttemptOrigin
    ) -> ResolvedDispatchLease:
        if not origin.activity_id:
            raise GatewayAccessDeniedError(
                f"Bound environment dispatch for {(origin.namespace, origin.workflow_id)!r} "
                "requires engine-verified activity_id"
            )
        existing = await self._col.find_one(
            {
                "kind": "step",
                "state": "claimed",
                "namespace": origin.namespace,
                "workflow_id": origin.workflow_id,
                "claimed_run_id": origin.run_id,
                "claimed_generation": origin.generation,
                "claimed_activity_id": origin.activity_id,
                "env_id": origin.env_id,
            }
        )
        if existing is not None:
            return ResolvedDispatchLease(
                kind="step",
                key=key,
                registration=_decode_registration(existing["registration"]),
                lease_id=str(existing["lease_id"]),
                claim_version=int(existing.get("claim_version", 0)),
            )
        claimed = await self._col.find_one_and_update(
            {
                "kind": "step",
                "state": "pending",
                "namespace": origin.namespace,
                "workflow_id": origin.workflow_id,
                "env_id": origin.env_id,
            },
            {
                "$set": {
                    "state": "claimed",
                    "claimed_run_id": origin.run_id,
                    "claimed_generation": origin.generation,
                    "claimed_activity_id": origin.activity_id,
                },
                "$inc": {"claim_version": 1},
            },
            return_document=ReturnDocument.AFTER,
        )
        if claimed is not None:
            return ResolvedDispatchLease(
                kind="step",
                key=key,
                registration=_decode_registration(claimed["registration"]),
                lease_id=str(claimed["lease_id"]),
                claim_version=int(claimed.get("claim_version", 0)),
            )
        raise GatewayAccessDeniedError(
            f"No pending admitted step lease for bound dispatch "
            f"{(origin.namespace, origin.workflow_id)!r} "
            f"(env_id={origin.env_id!r}, activity_id={origin.activity_id!r})"
        )

    async def resolve_workflow_origin(
        self, origin: AttemptOrigin
    ) -> tuple[AttemptDispatchKey, AttemptDispatchRegistration]:
        key = AttemptDispatchKey.from_origin(origin)
        return key, await self._claim_or_match_workflow(origin)

    async def resolve_origin(self, origin: AttemptOrigin) -> ResolvedDispatchLease:
        key = AttemptDispatchKey.from_origin(origin)
        exact = await self._col.find_one({"_id": _dispatch_doc_id(key)})
        if exact is not None:
            return ResolvedDispatchLease(
                kind="exact", key=key, registration=_decode_registration(exact["registration"])
            )
        wf_reg = await self._claim_or_match_workflow(origin)
        if origin.env_id is not None:
            return await self._claim_or_match_step(key, origin)
        return ResolvedDispatchLease(kind="workflow", key=key, registration=wf_reg)

    async def record_minted_token(
        self, lease: ResolvedDispatchLease, token_id: str
    ) -> bool:
        key = lease.key
        if lease.kind == "exact":
            res = await self._col.update_one(
                {"_id": _dispatch_doc_id(key)}, {"$set": {"last_token_id": token_id}}
            )
            return res.matched_count > 0
        if lease.kind == "step":
            if lease.lease_id is None:
                return False
            step_res = await self._col.update_one(
                {
                    "_id": _step_doc_id(key.namespace, key.workflow_id, lease.lease_id),
                    "kind": "step",
                    "state": "claimed",
                    "claimed_run_id": key.run_id,
                    "claimed_generation": key.generation,
                    "claimed_activity_id": key.activity_id,
                    "claim_version": lease.claim_version,
                },
                {"$set": {"last_token_id": token_id}},
            )
            return step_res.matched_count > 0
        wf_res = await self._col.update_one(
            {
                "_id": _workflow_doc_id(key.namespace, key.workflow_id),
                "state": "claimed",
                "claimed_run_id": key.run_id,
                "claimed_generation": key.generation,
            },
            {"$set": {"last_token_id": token_id}},
        )
        return wf_res.matched_count > 0

    async def last_token_id(self, key: AttemptDispatchKey) -> str | None:
        doc = await self._col.find_one({"_id": _dispatch_doc_id(key)})
        if doc is not None:
            return doc.get("last_token_id")
        if key.activity_id is not None:
            step_doc = await self._col.find_one(
                {
                    "kind": "step",
                    "state": "claimed",
                    "namespace": key.namespace,
                    "workflow_id": key.workflow_id,
                    "claimed_run_id": key.run_id,
                    "claimed_generation": key.generation,
                    "claimed_activity_id": key.activity_id,
                }
            )
            if step_doc is not None:
                return step_doc.get("last_token_id")
        wf_doc = await self._col.find_one(
            {
                "_id": _workflow_doc_id(key.namespace, key.workflow_id),
                "claimed_run_id": key.run_id,
                "claimed_generation": key.generation,
            }
        )
        return wf_doc.get("last_token_id") if wf_doc is not None else None

    async def last_token_id_for_workflow(
        self, *, namespace: str, workflow_id: str
    ) -> str | None:
        doc = await self._col.find_one({"_id": _workflow_doc_id(namespace, workflow_id)})
        return doc.get("last_token_id") if doc is not None else None

    async def last_token_id_for_step(
        self, *, namespace: str, workflow_id: str, lease_id: str
    ) -> str | None:
        doc = await self._col.find_one({"_id": _step_doc_id(namespace, workflow_id, lease_id)})
        return doc.get("last_token_id") if doc is not None else None

    async def pop_dispatch(self, key: AttemptDispatchKey) -> str | None:
        doc = await self._col.find_one_and_delete({"_id": _dispatch_doc_id(key)})
        if doc is not None:
            return doc.get("last_token_id")
        wf_doc = await self._col.find_one_and_delete(
            {
                "_id": _workflow_doc_id(key.namespace, key.workflow_id),
                "claimed_run_id": key.run_id,
                "claimed_generation": key.generation,
            }
        )
        return wf_doc.get("last_token_id") if wf_doc is not None else None

    async def pop_workflow(self, *, namespace: str, workflow_id: str) -> str | None:
        doc = await self._col.find_one_and_delete({"_id": _workflow_doc_id(namespace, workflow_id)})
        return doc.get("last_token_id") if doc is not None else None

    async def pop_step(
        self, *, namespace: str, workflow_id: str, lease_id: str
    ) -> str | None:
        doc = await self._col.find_one_and_delete(
            {"_id": _step_doc_id(namespace, workflow_id, lease_id)}
        )
        return doc.get("last_token_id") if doc is not None else None

    async def list_steps_for_workflow(
        self, *, namespace: str, workflow_id: str
    ) -> tuple[tuple[str, AttemptDispatchRegistration, str | None], ...]:
        cursor = self._col.find(
            {"kind": "step", "namespace": namespace, "workflow_id": workflow_id}
        )
        docs = [doc async for doc in cursor]
        return tuple(
            (
                str(doc["lease_id"]),
                _decode_registration(doc["registration"]),
                str(doc["last_token_id"]) if doc.get("last_token_id") else None,
            )
            for doc in docs
        )

    async def pop_all_steps_for_workflow(
        self, *, namespace: str, workflow_id: str
    ) -> tuple[tuple[AttemptDispatchRegistration, str | None], ...]:
        popped: list[tuple[AttemptDispatchRegistration, str | None]] = []
        cursor = self._col.find(
            {"kind": "step", "namespace": namespace, "workflow_id": workflow_id}
        )
        docs = [doc async for doc in cursor]
        for doc in docs:
            removed = await self._col.find_one_and_delete({"_id": doc["_id"]})
            if removed is not None:
                reg = _decode_registration(removed["registration"])
                tok = str(removed["last_token_id"]) if removed.get("last_token_id") else None
                popped.append((reg, tok))
        return tuple(popped)
