"""Narrow persistence, authorization, and downward policy ports for lumora.admissions (DP7c)."""

from typing import Any, Protocol
from uuid import UUID

from lumora.admissions.models import AdmissionRecord, AdmitExecutionRequest
from lumora.programs.revisions.manifest import (
    PinnedOperationBinding,
    PinnedResourceRef,
    RevisionManifest,
)


class AdmissionStore(Protocol):
    """Immutable persistence port for AdmissionRecord instances (K-08)."""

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
    ) -> Any: ...
