"""Resumable step.uid#visit occurrences and cursor-addressable event streams (C8, K-05)."""

from collections import deque
from collections.abc import Mapping
from enum import StrEnum
from typing import Literal

from pydantic import Field, JsonValue

from lumora.sdk import SdkModel, StreamDelivery


class StepOccurrenceStatus(StrEnum):
    """Lifecycle state of a single step.uid#visit execution occurrence."""

    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"


class StepOccurrence(SdkModel):
    """Single addressable execution occurrence keyed by (step.uid#visit, call_key)."""

    cursor: int = Field(ge=1)
    execution_id: str = Field(min_length=1)
    occurrence_key: str = Field(min_length=1)
    call_key: str = Field(min_length=1)
    target_kind: Literal["operation", "program"]
    target_key: str = Field(min_length=1)
    attempt: int = Field(default=1, ge=1)
    status: StepOccurrenceStatus = StepOccurrenceStatus.RUNNING
    child_execution_id: str | None = None
    started_epoch_ms: int = Field(ge=0)
    finished_epoch_ms: int | None = Field(default=None, ge=0)
    error_message: str | None = None


class OccurrenceCursorPage(SdkModel):
    """Resumable cursor page of StepOccurrence records for UI overlays (C8)."""

    execution_id: str
    items: tuple[StepOccurrence, ...] = ()
    next_cursor: int | None = Field(default=None, ge=1)
    total: int = Field(default=0, ge=0)
    has_more: bool = False


class ExecutionEventRecord(SdkModel):
    """Recorded execution stream event emitted by an Operation or Coordinator (C8)."""

    cursor: int = Field(ge=1)
    execution_id: str = Field(min_length=1)
    occurrence_key: str | None = None
    call_key: str | None = None
    event_type: str = Field(min_length=1)
    delivery: StreamDelivery
    payload: dict[str, JsonValue] = Field(default_factory=dict)
    emitted_epoch_ms: int = Field(ge=0)


class ExecutionEventPage(SdkModel):
    """Cursor-addressable stream page with explicit ring-eviction gap semantics (C8)."""

    execution_id: str
    events: tuple[ExecutionEventRecord, ...] = ()
    base_cursor: int = Field(default=0, ge=0)
    next_cursor: int | None = Field(default=None, ge=1)
    has_more: bool = False
    gap_detected: bool = False


class OccurrenceRecorder:
    """Append/update occurrence overlay log + bounded cursor-addressable event stream (C8)."""

    def __init__(self, execution_id: str, *, max_events: int = 2_000) -> None:
        if max_events < 1:
            raise ValueError("max_events must be >= 1")
        self._execution_id = execution_id
        self._cursor = 0
        self._by_key: dict[tuple[str, str], StepOccurrence] = {}
        self._event_cursor = 0
        self._max_events = max_events
        self._evicted_up_to = 0
        self._events: deque[ExecutionEventRecord] = deque()

    def record_start(
        self,
        *,
        occurrence_key: str,
        call_key: str,
        target_kind: Literal["operation", "program"],
        target_key: str,
        started_epoch_ms: int,
        attempt: int = 1,
        child_execution_id: str | None = None,
    ) -> StepOccurrence:
        self._cursor += 1
        rec = StepOccurrence(
            cursor=self._cursor,
            execution_id=self._execution_id,
            occurrence_key=occurrence_key,
            call_key=call_key,
            target_kind=target_kind,
            target_key=target_key,
            attempt=attempt,
            status=StepOccurrenceStatus.RUNNING,
            child_execution_id=child_execution_id,
            started_epoch_ms=started_epoch_ms,
        )
        self._by_key[(occurrence_key, call_key)] = rec
        return rec

    def record_finish(
        self,
        *,
        occurrence_key: str,
        call_key: str,
        status: StepOccurrenceStatus,
        finished_epoch_ms: int,
        child_execution_id: str | None = None,
        error_message: str | None = None,
    ) -> StepOccurrence | None:
        current = self._by_key.get((occurrence_key, call_key))
        if current is None:
            return None
        self._cursor += 1
        updated = current.model_copy(
            update={
                "cursor": self._cursor,
                "status": status,
                "finished_epoch_ms": finished_epoch_ms,
                "child_execution_id": child_execution_id or current.child_execution_id,
                "error_message": error_message,
            }
        )
        self._by_key[(occurrence_key, call_key)] = updated
        return updated

    def record_event(
        self,
        *,
        event_type: str,
        delivery: StreamDelivery,
        payload: Mapping[str, JsonValue],
        emitted_epoch_ms: int,
        occurrence_key: str | None = None,
        call_key: str | None = None,
    ) -> ExecutionEventRecord:
        self._event_cursor += 1
        rec = ExecutionEventRecord(
            cursor=self._event_cursor,
            execution_id=self._execution_id,
            occurrence_key=occurrence_key,
            call_key=call_key,
            event_type=event_type or "event",
            delivery=delivery,
            payload=dict(payload),
            emitted_epoch_ms=emitted_epoch_ms,
        )
        self._events.append(rec)
        while len(self._events) > self._max_events:
            dropped = self._events.popleft()
            self._evicted_up_to = dropped.cursor
        return rec

    def list_since(self, *, after_cursor: int = 0, limit: int = 100) -> OccurrenceCursorPage:
        if after_cursor < 0:
            raise ValueError("after_cursor must be >= 0")
        if limit < 1 or limit > 1000:
            raise ValueError("limit must be between 1 and 1000")
        ordered = sorted(self._by_key.values(), key=lambda rec: rec.cursor)
        filtered = [rec for rec in ordered if rec.cursor > after_cursor]
        page_items = tuple(filtered[:limit])
        has_more = len(filtered) > limit
        next_cursor = page_items[-1].cursor if page_items else None
        return OccurrenceCursorPage(
            execution_id=self._execution_id,
            items=page_items,
            next_cursor=next_cursor,
            total=len(self._by_key),
            has_more=has_more,
        )

    def list_events_since(self, *, after_cursor: int = 0, limit: int = 200) -> ExecutionEventPage:
        if after_cursor < 0:
            raise ValueError("after_cursor must be >= 0")
        if limit < 1 or limit > 1000:
            raise ValueError("limit must be between 1 and 1000")
        base_cursor = self._events[0].cursor if self._events else self._evicted_up_to
        gap = after_cursor > 0 and self._evicted_up_to > 0 and after_cursor < self._evicted_up_to
        filtered = [ev for ev in self._events if ev.cursor > after_cursor]
        page_items = tuple(filtered[:limit])
        has_more = len(filtered) > limit
        next_cursor = page_items[-1].cursor if page_items else None
        return ExecutionEventPage(
            execution_id=self._execution_id,
            events=page_items,
            base_cursor=base_cursor,
            next_cursor=next_cursor,
            has_more=has_more,
            gap_detected=gap,
        )

    def all_occurrences(self) -> tuple[StepOccurrence, ...]:
        return tuple(sorted(self._by_key.values(), key=lambda rec: rec.cursor))

    @property
    def latest_cursor(self) -> int:
        return self._cursor


class OccurrenceRegistry:
    """Owner-scoped registry of live/completed execution OccurrenceRecorders (C8)."""

    def __init__(self) -> None:
        self._entries: dict[str, tuple[str, OccurrenceRecorder]] = {}

    def register(self, execution_id: str, owner_id: str, recorder: OccurrenceRecorder) -> None:
        self._entries[execution_id] = (owner_id, recorder)

    def get_or_create(self, execution_id: str, owner_id: str) -> OccurrenceRecorder:
        existing = self._entries.get(execution_id)
        if existing is not None and existing[0] == owner_id:
            return existing[1]
        recorder = OccurrenceRecorder(execution_id)
        self._entries[execution_id] = (owner_id, recorder)
        return recorder

    async def lookup(
        self,
        execution_id: str,
        owner_id: str,
        *,
        after_cursor: int = 0,
        limit: int = 100,
    ) -> OccurrenceCursorPage | None:
        entry = self._entries.get(execution_id)
        if entry is None:
            return None
        rec_owner, recorder = entry
        if rec_owner != owner_id:
            return None
        return recorder.list_since(after_cursor=after_cursor, limit=limit)

    async def lookup_events(
        self,
        execution_id: str,
        owner_id: str,
        *,
        after_cursor: int = 0,
        limit: int = 200,
    ) -> ExecutionEventPage | None:
        entry = self._entries.get(execution_id)
        if entry is None:
            return None
        rec_owner, recorder = entry
        if rec_owner != owner_id:
            return None
        return recorder.list_events_since(after_cursor=after_cursor, limit=limit)
