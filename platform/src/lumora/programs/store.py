"""Hexagonal ProgramStore port and InMemoryProgramStore for drafts & immutable revisions (DP5)."""

import asyncio
from datetime import UTC, datetime
from typing import Protocol, runtime_checkable
from uuid import UUID

from pydantic import Field, JsonValue

from lumora.programs.errors import (
    ProgramAccessError,
    ProgramNotFoundError,
    ProgramVersionConflictError,
    RevisionNotFoundError,
)
from lumora.sdk import SdkModel


class ProgramDraftRecord(SdkModel):
    """Mutable Program draft record allowing incomplete work prior to Publish."""

    program_id: UUID
    owner_id: str = Field(min_length=1)
    name: str = Field(min_length=1)
    coordinator_key: str = Field(min_length=1)
    config: dict[str, JsonValue] = Field(default_factory=dict)
    version: int = Field(default=1, ge=1)
    latest_revision: int | None = Field(default=None, ge=1)
    updated_at: datetime = Field(default_factory=lambda: datetime.now(UTC))


class StoredRevisionRecord(SdkModel):
    """Immutable published Program revision with non-secret RevisionManifest payload."""

    program_id: UUID
    revision: int = Field(ge=1)
    owner_id: str = Field(min_length=1)
    name: str = Field(min_length=1)
    coordinator_key: str = Field(min_length=1)
    config: dict[str, JsonValue] = Field(default_factory=dict)
    manifest: dict[str, JsonValue] = Field(default_factory=dict)
    content_digest: str = Field(pattern=r"^[a-f0-9]{64}$")
    published_at: datetime = Field(default_factory=lambda: datetime.now(UTC))


@runtime_checkable
class ProgramStore(Protocol):
    """Storage port isolating Program drafts and immutable revisions from MongoDB/SQLite."""

    async def create_draft(self, record: ProgramDraftRecord) -> ProgramDraftRecord: ...

    async def get_draft(self, program_id: UUID) -> ProgramDraftRecord | None: ...

    async def update_draft(
        self,
        record: ProgramDraftRecord,
        *,
        expected_version: int | None = None,
    ) -> ProgramDraftRecord: ...

    async def list_drafts(self, owner_id: str) -> tuple[ProgramDraftRecord, ...]: ...

    async def delete_draft(
        self,
        program_id: UUID,
        owner_id: str,
        *,
        expected_version: int | None = None,
    ) -> None: ...

    async def save_revision(self, revision: StoredRevisionRecord) -> StoredRevisionRecord: ...

    async def get_revision(
        self,
        program_id: UUID,
        revision: int,
    ) -> StoredRevisionRecord | None: ...

    async def list_revisions(self, program_id: UUID) -> tuple[StoredRevisionRecord, ...]: ...


class InMemoryProgramStore:
    """Thread/async-safe in-memory ProgramStore implementation for tests and local runs."""

    def __init__(self) -> None:
        self._lock = asyncio.Lock()
        self._drafts: dict[UUID, ProgramDraftRecord] = {}
        self._revisions: dict[tuple[UUID, int], StoredRevisionRecord] = {}

    async def create_draft(self, record: ProgramDraftRecord) -> ProgramDraftRecord:
        async with self._lock:
            if record.program_id in self._drafts:
                raise ProgramVersionConflictError(f"Program {record.program_id} already exists")
            stored = record.model_copy(deep=True)
            self._drafts[record.program_id] = stored
            return stored.model_copy(deep=True)

    async def get_draft(self, program_id: UUID) -> ProgramDraftRecord | None:
        async with self._lock:
            rec = self._drafts.get(program_id)
            return rec.model_copy(deep=True) if rec is not None else None

    async def update_draft(
        self,
        record: ProgramDraftRecord,
        *,
        expected_version: int | None = None,
    ) -> ProgramDraftRecord:
        async with self._lock:
            existing = self._drafts.get(record.program_id)
            if existing is None:
                raise ProgramNotFoundError(f"Program {record.program_id} not found")
            if existing.owner_id != record.owner_id:
                raise ProgramAccessError(f"Program {record.program_id} belongs to another owner")
            if expected_version is not None and existing.version != expected_version:
                raise ProgramVersionConflictError(
                    f"Program {record.program_id} expected version {expected_version}, "
                    f"actual {existing.version}"
                )
            updated = existing.model_copy(
                deep=True,
                update={
                    "name": record.name,
                    "coordinator_key": record.coordinator_key,
                    "config": dict(record.config),
                    "version": existing.version + 1,
                    "updated_at": datetime.now(UTC),
                },
            )
            self._drafts[record.program_id] = updated
            return updated.model_copy(deep=True)

    async def list_drafts(self, owner_id: str) -> tuple[ProgramDraftRecord, ...]:
        async with self._lock:
            items = [
                rec.model_copy(deep=True)
                for rec in self._drafts.values()
                if rec.owner_id == owner_id
            ]
            return tuple(sorted(items, key=lambda r: str(r.program_id)))

    async def delete_draft(
        self,
        program_id: UUID,
        owner_id: str,
        *,
        expected_version: int | None = None,
    ) -> None:
        async with self._lock:
            existing = self._drafts.get(program_id)
            if existing is None:
                raise ProgramNotFoundError(f"Program {program_id} not found")
            if existing.owner_id != owner_id:
                raise ProgramAccessError(f"Program {program_id} belongs to another owner")
            if expected_version is not None and existing.version != expected_version:
                raise ProgramVersionConflictError(
                    f"Program {program_id} expected version {expected_version}, "
                    f"actual {existing.version}"
                )
            del self._drafts[program_id]

    async def save_revision(self, revision: StoredRevisionRecord) -> StoredRevisionRecord:
        async with self._lock:
            key = (revision.program_id, revision.revision)
            if key in self._revisions:
                raise ProgramVersionConflictError(
                    f"Revision {revision.program_id}@{revision.revision} already exists"
                )
            draft = self._drafts.get(revision.program_id)
            if draft is None:
                raise ProgramNotFoundError(f"Program {revision.program_id} not found")
            if draft.owner_id != revision.owner_id:
                raise ProgramAccessError(f"Program {revision.program_id} belongs to another owner")
            stored = revision.model_copy(deep=True)
            self._revisions[key] = stored
            self._drafts[revision.program_id] = draft.model_copy(
                update={
                    "latest_revision": max(draft.latest_revision or 0, revision.revision),
                    "version": draft.version + 1,
                    "updated_at": datetime.now(UTC),
                }
            )
            return stored.model_copy(deep=True)

    async def get_revision(
        self,
        program_id: UUID,
        revision: int,
    ) -> StoredRevisionRecord | None:
        async with self._lock:
            rec = self._revisions.get((program_id, revision))
            return rec.model_copy(deep=True) if rec is not None else None

    async def list_revisions(self, program_id: UUID) -> tuple[StoredRevisionRecord, ...]:
        async with self._lock:
            items = [
                rec.model_copy(deep=True)
                for (pid, _), rec in self._revisions.items()
                if pid == program_id
            ]
            return tuple(sorted(items, key=lambda r: r.revision))


async def require_owned_revision(
    store: ProgramStore,
    program_id: UUID,
    revision: int,
    *,
    owner_id: str,
) -> StoredRevisionRecord:
    """Load an immutable Program@rev enforcing owner isolation fail-closed."""
    rec = await store.get_revision(program_id, revision)
    if rec is None:
        raise RevisionNotFoundError(f"Program revision {program_id}@{revision} not found")
    if rec.owner_id != owner_id:
        raise ProgramAccessError(f"Program revision {program_id}@{revision} is not accessible")
    return rec
