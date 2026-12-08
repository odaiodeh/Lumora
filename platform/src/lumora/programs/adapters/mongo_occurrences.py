"""Durable cross-process MongoDB OccurrenceStore for C8 remote execution overlays (DP5)."""

from typing import Any, Literal

from pymongo import ReturnDocument
from pymongo.asynchronous.database import AsyncDatabase

from lumora.programs.occurrences import (
    OccurrenceCursorPage,
    StepOccurrence,
    StepOccurrenceStatus,
)

_ITEMS_COLLECTION = "execution_occurrences"
_COUNTERS_COLLECTION = "execution_occurrence_counters"


class MongoOccurrenceStore:
    """Shared MongoDB occurrence log allowing API processes to observe remote worker steps."""

    def __init__(self, database: AsyncDatabase[dict[str, Any]]) -> None:
        self._items = database[_ITEMS_COLLECTION]
        self._counters = database[_COUNTERS_COLLECTION]

    async def initialize(self) -> None:
        await self._items.create_index([("execution_id", 1), ("owner_id", 1), ("cursor", 1)])
        await self._items.create_index(
            [("execution_id", 1), ("occurrence_key", 1), ("call_key", 1)],
            unique=True,
        )

    async def _next_cursor(self, execution_id: str) -> int:
        doc = await self._counters.find_one_and_update(
            {"_id": execution_id},
            {"$inc": {"seq": 1}},
            upsert=True,
            return_document=ReturnDocument.AFTER,
        )
        return int(doc["seq"])

    async def record_start(
        self,
        *,
        execution_id: str,
        owner_id: str,
        occurrence_key: str,
        call_key: str,
        target_kind: Literal["operation", "program"],
        target_key: str,
        started_epoch_ms: int,
        attempt: int = 1,
        child_execution_id: str | None = None,
    ) -> StepOccurrence:
        cursor = await self._next_cursor(execution_id)
        rec = StepOccurrence(
            cursor=cursor,
            execution_id=execution_id,
            occurrence_key=occurrence_key,
            call_key=call_key,
            target_kind=target_kind,
            target_key=target_key,
            attempt=attempt,
            status=StepOccurrenceStatus.RUNNING,
            child_execution_id=child_execution_id,
            started_epoch_ms=started_epoch_ms,
        )
        await self._items.replace_one(
            {
                "execution_id": execution_id,
                "occurrence_key": occurrence_key,
                "call_key": call_key,
            },
            {"owner_id": owner_id, **rec.model_dump(mode="json")},
            upsert=True,
        )
        return rec

    async def record_finish(
        self,
        *,
        execution_id: str,
        owner_id: str,
        occurrence_key: str,
        call_key: str,
        status: StepOccurrenceStatus,
        finished_epoch_ms: int,
        error_message: str | None = None,
        child_execution_id: str | None = None,
    ) -> None:
        cursor = await self._next_cursor(execution_id)
        updates: dict[str, Any] = {
            "cursor": cursor,
            "status": status.value,
            "finished_epoch_ms": finished_epoch_ms,
            "error_message": error_message,
        }
        if child_execution_id is not None:
            updates["child_execution_id"] = child_execution_id
        await self._items.update_one(
            {
                "execution_id": execution_id,
                "owner_id": owner_id,
                "occurrence_key": occurrence_key,
                "call_key": call_key,
            },
            {"$set": updates},
        )

    async def lookup(
        self,
        execution_id: str,
        owner_id: str,
        *,
        after_cursor: int = 0,
        limit: int = 100,
    ) -> OccurrenceCursorPage | None:
        total = await self._items.count_documents(
            {"execution_id": execution_id, "owner_id": owner_id}
        )
        if total == 0:
            return None
        cursor = (
            self._items.find(
                {
                    "execution_id": execution_id,
                    "owner_id": owner_id,
                    "cursor": {"$gt": after_cursor},
                },
                {"_id": 0, "owner_id": 0},
            )
            .sort("cursor", 1)
            .limit(limit + 1)
        )
        raw_docs = [doc async for doc in cursor]
        has_more = len(raw_docs) > limit
        items = tuple(StepOccurrence.model_validate(doc) for doc in raw_docs[:limit])
        next_cursor = items[-1].cursor if items else (after_cursor if after_cursor > 0 else None)
        return OccurrenceCursorPage(
            execution_id=execution_id,
            items=items,
            next_cursor=next_cursor,
            total=total,
            has_more=has_more,
        )

    async def count_for_execution(self, execution_id: str, owner_id: str) -> int:
        return int(
            await self._items.count_documents(
                {"execution_id": execution_id, "owner_id": owner_id}
            )
        )
