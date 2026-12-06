"""MongoDB immutable AdmissionStore with durable atomic launch claims & lifecycle state."""

from collections.abc import Collection, Sequence
from typing import Any
from uuid import UUID

from pymongo import ASCENDING, DESCENDING, WriteConcern
from pymongo.asynchronous.database import AsyncDatabase
from pymongo.errors import DuplicateKeyError

from lumora.admissions.errors import AdmissionConflictError
from lumora.admissions.models import (
    AdmissionRecord,
    ExecutionLifecycleRecord,
    ExecutionRunStatus,
    verify_admission_record_integrity,
)


def _parse_verified(doc: dict[str, Any]) -> AdmissionRecord:
    record = AdmissionRecord.model_validate({k: v for k, v in doc.items() if k != "_id"})
    return verify_admission_record_integrity(record)


def _parse_lifecycle(doc: dict[str, Any]) -> ExecutionLifecycleRecord:
    return ExecutionLifecycleRecord.model_validate({k: v for k, v in doc.items() if k != "_id"})


class MongoAdmissionStore:
    """MongoDB persistence adapter for immutable AdmissionRecords & durable launch claims."""

    def __init__(self, database: AsyncDatabase[dict[str, Any]]) -> None:
        wc = WriteConcern(w="majority")
        self._col = database.get_collection("v4_admissions", write_concern=wc)
        self._launches = database.get_collection("v4_execution_launches", write_concern=wc)

    async def initialize(self) -> None:
        await self._col.create_index([("root_execution_id", ASCENDING)])
        await self._col.create_index(
            [
                ("tenant_id", ASCENDING),
                ("principal_id", ASCENDING),
                ("admitted_at_epoch_ms", DESCENDING),
            ]
        )
        await self._col.create_index(
            [("tenant_id", ASCENDING), ("principal_id", ASCENDING), ("idempotency_key", ASCENDING)],
            unique=True,
            partialFilterExpression={"idempotency_key": {"$type": "string"}},
        )

    async def create(self, record: AdmissionRecord) -> AdmissionRecord:
        verify_admission_record_integrity(record)
        payload = record.model_dump(mode="json")
        try:
            await self._col.insert_one({"_id": record.execution_id, **payload})
            return record.model_copy(deep=True)
        except DuplicateKeyError:
            existing = await self.get_by_execution_id(record.execution_id)
            if existing is not None:
                if existing.request_fingerprint == record.request_fingerprint:
                    return existing
                raise AdmissionConflictError(
                    f"Execution {record.execution_id!r} already admitted with different parameters"
                ) from None
            if record.idempotency_key is not None:
                by_idem = await self.get_by_idempotency_key(
                    tenant_id=record.tenant_id,
                    principal_id=record.principal_id,
                    idempotency_key=record.idempotency_key,
                )
                if by_idem is not None:
                    if by_idem.request_fingerprint == record.request_fingerprint:
                        return by_idem
                    raise AdmissionConflictError(
                        f"Idempotency key {record.idempotency_key!r} belongs to a different request"
                    ) from None
            raise AdmissionConflictError("AdmissionRecord insert conflicted concurrently") from None

    async def get_by_execution_id(self, execution_id: str) -> AdmissionRecord | None:
        doc = await self._col.find_one({"_id": execution_id})
        return _parse_verified(doc) if doc is not None else None

    async def get_by_idempotency_key(
        self,
        *,
        tenant_id: str,
        principal_id: str,
        idempotency_key: str,
    ) -> AdmissionRecord | None:
        doc = await self._col.find_one(
            {
                "tenant_id": tenant_id,
                "principal_id": principal_id,
                "idempotency_key": idempotency_key,
            }
        )
        return _parse_verified(doc) if doc is not None else None

    async def list_by_root(self, root_execution_id: str) -> tuple[AdmissionRecord, ...]:
        docs = (
            await self._col.find({"root_execution_id": root_execution_id})
            .sort([("admitted_at_epoch_ms", ASCENDING), ("_id", ASCENDING)])
            .to_list(length=None)
        )
        return tuple(_parse_verified(doc) for doc in docs)

    async def list_by_principal(
        self,
        *,
        tenant_id: str,
        principal_id: str,
        principal_ids: Collection[str] | None = None,
        program_id: UUID | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> tuple[AdmissionRecord, ...]:
        if isinstance(limit, bool) or limit < 1:
            raise ValueError("limit must be a positive integer")
        if isinstance(offset, bool) or offset < 0:
            raise ValueError("offset must be a non-negative integer")
        allowed = sorted({principal_id, *(principal_ids or ())})
        query: dict[str, Any] = {
            "tenant_id": tenant_id,
            "principal_id": {"$in": allowed} if len(allowed) > 1 else principal_id,
        }
        if program_id is not None:
            query["program_id"] = str(program_id)
        docs = (
            await self._col.find(query)
            .sort([("admitted_at_epoch_ms", DESCENDING), ("_id", ASCENDING)])
            .skip(offset)
            .limit(limit)
            .to_list(length=limit)
        )
        return tuple(_parse_verified(doc) for doc in docs)

    async def claim_launch(self, execution_id: str, *, started_at_epoch_ms: int) -> bool:
        rec = ExecutionLifecycleRecord(
            execution_id=execution_id,
            status=ExecutionRunStatus.RUNNING,
            started_at_epoch_ms=started_at_epoch_ms,
        )
        try:
            await self._launches.insert_one({"_id": execution_id, **rec.model_dump(mode="json")})
            return True
        except DuplicateKeyError:
            return False

    async def release_launch_claim(self, execution_id: str) -> None:
        await self._launches.delete_one(
            {"_id": execution_id, "status": ExecutionRunStatus.RUNNING.value}
        )

    async def finish_launch(
        self,
        execution_id: str,
        *,
        status: ExecutionRunStatus,
        error_code: str | None = None,
        error_message: str | None = None,
        finished_at_epoch_ms: int,
    ) -> None:
        await self._launches.update_one(
            {"_id": execution_id},
            {
                "$set": {
                    "execution_id": execution_id,
                    "status": status.value,
                    "error_code": error_code,
                    "error_message": error_message,
                    "finished_at_epoch_ms": finished_at_epoch_ms,
                },
                "$setOnInsert": {"started_at_epoch_ms": finished_at_epoch_ms},
            },
            upsert=True,
        )

    async def get_launch_state(self, execution_id: str) -> ExecutionLifecycleRecord | None:
        doc = await self._launches.find_one({"_id": execution_id})
        return _parse_lifecycle(doc) if doc is not None else None

    async def list_launch_states(
        self, execution_ids: Sequence[str]
    ) -> dict[str, ExecutionLifecycleRecord]:
        if not execution_ids:
            return {}
        docs = await self._launches.find({"_id": {"$in": list(execution_ids)}}).to_list(
            length=None
        )
        return {str(doc["_id"]): _parse_lifecycle(doc) for doc in docs}
