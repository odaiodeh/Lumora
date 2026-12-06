"""In-memory AdmissionStore with atomic durable-semantics launch claims (zero infra SDKs)."""

import asyncio
from collections.abc import Collection, Sequence
from uuid import UUID

from lumora.admissions.errors import AdmissionConflictError
from lumora.admissions.models import (
    AdmissionRecord,
    ExecutionLifecycleRecord,
    ExecutionRunStatus,
    verify_admission_record_integrity,
)


class InMemoryAdmissionStore:
    """In-memory immutable AdmissionStore enforcing unique execution_id, idempotency & launches."""

    def __init__(self) -> None:
        self._by_exec: dict[str, AdmissionRecord] = {}
        self._by_idem: dict[tuple[str, str, str], str] = {}
        self._launches: dict[str, ExecutionLifecycleRecord] = {}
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
        allowed = set(principal_ids) if principal_ids is not None else {principal_id}
        allowed.add(principal_id)
        async with self._lock:
            items = [
                verify_admission_record_integrity(rec).model_copy(deep=True)
                for rec in self._by_exec.values()
                if rec.tenant_id == tenant_id
                and rec.principal_id in allowed
                and (program_id is None or rec.program_id == program_id)
            ]
            items.sort(key=lambda r: (-r.admitted_at_epoch_ms, r.execution_id))
            return tuple(items[offset : offset + limit])

    async def claim_launch(self, execution_id: str, *, started_at_epoch_ms: int) -> bool:
        async with self._lock:
            if execution_id in self._launches:
                return False
            self._launches[execution_id] = ExecutionLifecycleRecord(
                execution_id=execution_id,
                status=ExecutionRunStatus.RUNNING,
                started_at_epoch_ms=started_at_epoch_ms,
            )
            return True

    async def release_launch_claim(self, execution_id: str) -> None:
        async with self._lock:
            state = self._launches.get(execution_id)
            if state is not None and state.status is ExecutionRunStatus.RUNNING:
                self._launches.pop(execution_id, None)

    async def finish_launch(
        self,
        execution_id: str,
        *,
        status: ExecutionRunStatus,
        error_code: str | None = None,
        error_message: str | None = None,
        finished_at_epoch_ms: int,
    ) -> None:
        async with self._lock:
            existing = self._launches.get(execution_id)
            started = existing.started_at_epoch_ms if existing is not None else finished_at_epoch_ms
            self._launches[execution_id] = ExecutionLifecycleRecord(
                execution_id=execution_id,
                status=status,
                error_code=error_code,
                error_message=error_message,
                started_at_epoch_ms=started,
                finished_at_epoch_ms=finished_at_epoch_ms,
            )

    async def get_launch_state(self, execution_id: str) -> ExecutionLifecycleRecord | None:
        async with self._lock:
            state = self._launches.get(execution_id)
            return state.model_copy(deep=True) if state is not None else None

    async def list_launch_states(
        self, execution_ids: Sequence[str]
    ) -> dict[str, ExecutionLifecycleRecord]:
        async with self._lock:
            return {
                eid: self._launches[eid].model_copy(deep=True)
                for eid in execution_ids
                if eid in self._launches
            }
