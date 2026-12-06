"""MongoDB immutable AdmissionStore enforcing unique execution_id and idempotency keys."""

from typing import Any

from pymongo import ASCENDING, WriteConcern
from pymongo.asynchronous.database import AsyncDatabase
from pymongo.errors import DuplicateKeyError

from lumora.admissions.errors import AdmissionConflictError
from lumora.admissions.models import AdmissionRecord, verify_admission_record_integrity


def _parse_verified(doc: dict[str, Any]) -> AdmissionRecord:
    record = AdmissionRecord.model_validate({k: v for k, v in doc.items() if k != "_id"})
    return verify_admission_record_integrity(record)


class MongoAdmissionStore:
    """MongoDB persistence adapter for immutable AdmissionRecords (K-08)."""

    def __init__(self, database: AsyncDatabase[dict[str, Any]]) -> None:
        self._col = database.get_collection(
            "v4_admissions", write_concern=WriteConcern(w="majority")
        )

    async def initialize(self) -> None:
        await self._col.create_index([("root_execution_id", ASCENDING)])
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
