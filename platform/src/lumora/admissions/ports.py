"""Narrow persistence, authorization, and downward policy ports for lumora.admissions (DP7c)."""

from collections.abc import Collection, Mapping, Sequence
from typing import Any, Protocol, runtime_checkable
from uuid import UUID

from lumora.admissions.models import (
    AdmissionRecord,
    AdmitExecutionRequest,
    ExecutionLifecycleRecord,
    ExecutionRunStatus,
)
from lumora.operations.mediation import ExecutionPlacement
from lumora.programs.revisions.manifest import (
    PinnedOperationBinding,
    PinnedResourceRef,
    RevisionManifest,
)
from lumora.programs.store import StoredRevisionRecord


class AdmissionStore(Protocol):
    """Immutable persistence + atomic launch-claim port for AdmissionRecords (K-08)."""

    async def create(self, record: AdmissionRecord) -> AdmissionRecord: ...

    async def get_by_execution_id(self, execution_id: str) -> AdmissionRecord | None: ...

    async def get_by_idempotency_key(
        self,
        *,
        tenant_id: str,
        principal_id: str,
        idempotency_key: str,
    ) -> AdmissionRecord | None: ...

    async def list_by_root(self, root_execution_id: str) -> tuple[AdmissionRecord, ...]: ...

    async def list_by_principal(
        self,
        *,
        tenant_id: str,
        principal_id: str,
        principal_ids: Collection[str] | None = None,
        program_id: UUID | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> tuple[AdmissionRecord, ...]: ...

    async def claim_launch(self, execution_id: str, *, started_at_epoch_ms: int) -> bool: ...

    async def release_launch_claim(self, execution_id: str) -> None: ...

    async def finish_launch(
        self,
        execution_id: str,
        *,
        status: ExecutionRunStatus,
        error_code: str | None = None,
        error_message: str | None = None,
        finished_at_epoch_ms: int,
    ) -> None: ...

    async def get_launch_state(self, execution_id: str) -> ExecutionLifecycleRecord | None: ...

    async def list_launch_states(
        self, execution_ids: Sequence[str]
    ) -> dict[str, ExecutionLifecycleRecord]: ...


class ProgramExecutionAuthorizer(Protocol):
    """Optional authorization port permitting a non-owner caller to run a shared Program@rev."""

    async def can_execute(
        self,
        *,
        tenant_id: str,
        principal_id: str,
        program_id: UUID,
        program_owner_id: str,
        program_revision: int | None = None,
    ) -> bool: ...


@runtime_checkable
class ExecutionObserverAuthorizer(Protocol):
    """Optional read-only observation port for subscription owners watching svc:* runs."""

    async def can_observe(
        self,
        *,
        tenant_id: str,
        observer_id: str,
        record: AdmissionRecord,
    ) -> bool: ...

    async def observable_service_principals(
        self,
        *,
        tenant_id: str,
        observer_id: str,
    ) -> tuple[str, ...]: ...


class AdmissionPolicyHook(Protocol):
    """Downward port allowing DP9 AdmissionPolicy to gate DP7 AdmitExecution (S-01, S-02)."""

    def policy_snapshot_digest(self) -> str: ...

    def check_admission(
        self,
        *,
        request: AdmitExecutionRequest,
        manifest: RevisionManifest,
        operations: tuple[PinnedOperationBinding, ...],
        resources: tuple[PinnedResourceRef, ...],
        operation_placements: Mapping[str, ExecutionPlacement] | None = None,
    ) -> Any: ...


class AdmittedProgramLauncher(Protocol):
    """Downward port allowing bootstrap to route admitted launches through Run Engine hosts."""

    async def should_launch(self, record: AdmissionRecord, manifest: RevisionManifest) -> bool: ...

    async def launch(
        self,
        record: AdmissionRecord,
        *,
        manifest: RevisionManifest,
        revision: StoredRevisionRecord,
        input_data: Mapping[str, Any],
    ) -> Any: ...

    async def count_occurrences(self, record: AdmissionRecord) -> int: ...
