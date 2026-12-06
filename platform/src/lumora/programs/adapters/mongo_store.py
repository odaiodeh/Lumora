"""MongoDB adapter for ProgramStore (drafts & immutable RevisionManifests) behind hexagonal port."""

from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from pymongo import ReturnDocument
from pymongo.asynchronous.database import AsyncDatabase
from pymongo.errors import DuplicateKeyError

from lumora.programs.errors import (
    ProgramAccessError,
    ProgramNotFoundError,
    ProgramVersionConflictError,
)
from lumora.programs.store import ProgramDraftRecord, StoredRevisionRecord


class MongoProgramStore:
    """Async MongoDB ProgramStore adapter keeping pymongo strictly outside domain/application."""

    def __init__(self, database: AsyncDatabase[dict[str, Any]]) -> None:
        self._drafts = database["v4_program_drafts"]
        self._revisions = database["v4_program_revisions"]

    async def initialize(self) -> None:
        await self._drafts.create_index("program_id", unique=True)
        await self._drafts.create_index("owner_id")
        await self._revisions.create_index([("program_id", 1), ("revision", 1)], unique=True)

    async def create_draft(self, record: ProgramDraftRecord) -> ProgramDraftRecord:
        doc = record.model_dump(mode="json")
        try:
            await self._drafts.insert_one(doc)
        except DuplicateKeyError:
            raise ProgramVersionConflictError(
                f"Program {record.program_id} already exists"
            ) from None
        return record.model_copy(deep=True)

    async def get_draft(self, program_id: UUID) -> ProgramDraftRecord | None:
        doc = await self._drafts.find_one({"program_id": str(program_id)}, {"_id": 0})
        return ProgramDraftRecord.model_validate(doc) if doc is not None else None

    async def update_draft(
        self,
        record: ProgramDraftRecord,
        *,
        expected_version: int | None = None,
    ) -> ProgramDraftRecord:
        existing = await self.get_draft(record.program_id)
        if existing is None:
            raise ProgramNotFoundError(f"Program {record.program_id} not found")
        if existing.owner_id != record.owner_id:
            raise ProgramAccessError(f"Program {record.program_id} belongs to another owner")
        query: dict[str, Any] = {"program_id": str(record.program_id), "owner_id": record.owner_id}
        if expected_version is not None:
            query["version"] = expected_version
        now_iso = datetime.now(UTC).isoformat()
        updated_doc = await self._drafts.find_one_and_update(
            query,
            {
                "$set": {
                    "name": record.name,
                    "coordinator_key": record.coordinator_key,
                    "config": dict(record.config),
                    "updated_at": now_iso,
                },
                "$inc": {"version": 1},
            },
            projection={"_id": 0},
            return_document=ReturnDocument.AFTER,
        )
        if updated_doc is None:
            raise ProgramVersionConflictError(
                f"Program {record.program_id} version conflict (expected={expected_version})"
            )
        return ProgramDraftRecord.model_validate(updated_doc)

    async def list_drafts(self, owner_id: str) -> tuple[ProgramDraftRecord, ...]:
        docs = (
            await self._drafts.find({"owner_id": owner_id}, {"_id": 0})
            .sort("program_id", 1)
            .to_list(None)
        )
        return tuple(ProgramDraftRecord.model_validate(d) for d in docs)

    async def delete_draft(
        self,
        program_id: UUID,
        owner_id: str,
        *,
        expected_version: int | None = None,
    ) -> None:
        existing = await self.get_draft(program_id)
        if existing is None:
            raise ProgramNotFoundError(f"Program {program_id} not found")
        if existing.owner_id != owner_id:
            raise ProgramAccessError(f"Program {program_id} belongs to another owner")
        query: dict[str, Any] = {"program_id": str(program_id), "owner_id": owner_id}
        if expected_version is not None:
            query["version"] = expected_version
        res = await self._drafts.delete_one(query)
        if res.deleted_count == 0:
            raise ProgramVersionConflictError(
                f"Program {program_id} version conflict during delete"
            )

    async def save_revision(self, revision: StoredRevisionRecord) -> StoredRevisionRecord:
        existing = await self.get_draft(revision.program_id)
        if existing is None:
            raise ProgramNotFoundError(f"Program {revision.program_id} not found")
        if existing.owner_id != revision.owner_id:
            raise ProgramAccessError(f"Program {revision.program_id} belongs to another owner")
        doc = revision.model_dump(mode="json")
        try:
            await self._revisions.insert_one(doc)
        except DuplicateKeyError:
            raise ProgramVersionConflictError(
                f"Revision {revision.program_id}@{revision.revision} already exists"
            ) from None
        try:
            res = await self._drafts.update_one(
                {"program_id": str(revision.program_id), "owner_id": revision.owner_id},
                {
                    "$max": {"latest_revision": revision.revision},
                    "$set": {"updated_at": datetime.now(UTC).isoformat()},
                    "$inc": {"version": 1},
                },
            )
        except Exception:
            await self._revisions.delete_one(
                {"program_id": str(revision.program_id), "revision": revision.revision}
            )
            raise
        if res.matched_count == 0:
            await self._revisions.delete_one(
                {"program_id": str(revision.program_id), "revision": revision.revision}
            )
            raise ProgramNotFoundError(
                f"Program {revision.program_id} disappeared during revision publication"
            )
        return revision.model_copy(deep=True)

    async def get_revision(
        self,
        program_id: UUID,
        revision: int,
    ) -> StoredRevisionRecord | None:
        doc = await self._revisions.find_one(
            {"program_id": str(program_id), "revision": revision}, {"_id": 0}
        )
        return StoredRevisionRecord.model_validate(doc) if doc is not None else None

    async def list_revisions(self, program_id: UUID) -> tuple[StoredRevisionRecord, ...]:
        docs = (
            await self._revisions.find({"program_id": str(program_id)}, {"_id": 0})
            .sort("revision", 1)
            .to_list(None)
        )
        return tuple(StoredRevisionRecord.model_validate(d) for d in docs)
