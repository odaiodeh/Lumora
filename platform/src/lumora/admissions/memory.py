"""In-memory AdmissionStore for pure unit tests (zero infra SDKs)."""

import asyncio

from lumora.admissions.errors import AdmissionConflictError
from lumora.admissions.models import AdmissionRecord, verify_admission_record_integrity


class InMemoryAdmissionStore:
    """In-memory immutable AdmissionStore enforcing unique execution_id & idempotency keys."""

    def __init__(self) -> None:
        self._by_exec: dict[str, AdmissionRecord] = {}
        self._by_idem: dict[tuple[str, str, str], str] = {}
        self._lock = asyncio.Lock()

    async def create(self, record: AdmissionRecord) -> AdmissionRecord:
        verify_admission_record_integrity(record)
        async with self._lock:
            existing = self._by_exec.get(record.execution_id)
            if existing is not None:
                verify_admission_record_integrity(existing)
                if existing.request_fingerprint == record.request_fingerprint:
                    return existing.model_copy(deep=True)
                raise AdmissionConflictError(
                    f"Execution {record.execution_id!r} already admitted with different parameters"
                )
            if record.idempotency_key is not None:
                idem_key = (record.tenant_id, record.principal_id, record.idempotency_key)
                prev_exec = self._by_idem.get(idem_key)
                if prev_exec is not None:
                    prev = verify_admission_record_integrity(self._by_exec[prev_exec])
                    if prev.request_fingerprint == record.request_fingerprint:
                        return prev.model_copy(deep=True)
                    raise AdmissionConflictError(
                        f"Idempotency key {record.idempotency_key!r} belongs to a different request"
                    )
                self._by_idem[idem_key] = record.execution_id
            copy = record.model_copy(deep=True)
            self._by_exec[record.execution_id] = copy
            return copy.model_copy(deep=True)

    async def get_by_execution_id(self, execution_id: str) -> AdmissionRecord | None:
        async with self._lock:
            rec = self._by_exec.get(execution_id)
            if rec is None:
                return None
            return verify_admission_record_integrity(rec).model_copy(deep=True)

    async def get_by_idempotency_key(
        self,
        *,
        tenant_id: str,
        principal_id: str,
        idempotency_key: str,
    ) -> AdmissionRecord | None:
        async with self._lock:
            exec_id = self._by_idem.get((tenant_id, principal_id, idempotency_key))
            if exec_id is None:
                return None
            return verify_admission_record_integrity(self._by_exec[exec_id]).model_copy(deep=True)

    async def list_by_root(self, root_execution_id: str) -> tuple[AdmissionRecord, ...]:
        async with self._lock:
            items = [
                verify_admission_record_integrity(rec).model_copy(deep=True)
                for rec in self._by_exec.values()
                if rec.root_execution_id == root_execution_id
            ]
            items.sort(key=lambda r: (r.admitted_at_epoch_ms, r.execution_id))
            return tuple(items)
