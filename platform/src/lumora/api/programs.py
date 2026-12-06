"""v4 FastAPI router for Programs, RevisionManifest Publish/Drift/Republish, and C8 cursors."""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from pydantic import BaseModel, ConfigDict, Field, JsonValue

from lumora.admissions.errors import AdmissionDeniedError, AdmissionNotFoundError
from lumora.api.dependencies import (
    DEFAULT_TENANT_ID,
    EventLookup,
    HttpServices,
    authenticated,
    get_services,
    owner_key,
)
from lumora.catalog import ShapeRuleError, UnknownDescriptorError
from lumora.operations import MediationContainmentError
from lumora.policy import PolicyDeniedError
from lumora.programs.errors import (
    ProgramAccessError,
    ProgramNotFoundError,
    ProgramValidationError,
    ProgramVersionConflictError,
    RevisionDriftError,
    RevisionNotFoundError,
)
from lumora.programs.occurrences import (
    ExecutionEventPage,
    ExecutionEventRecord,
    OccurrenceCursorPage,
    OccurrenceRegistry,
)
from lumora.programs.revisions.manifest import DriftReport
from lumora.programs.revisions.publisher import ProgramPublishService
from lumora.programs.store import ProgramDraftRecord, ProgramStore, StoredRevisionRecord
from lumora.services.identity.domain import Identity


class CreateProgramRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(min_length=1)
    coordinator_key: str = Field(min_length=1)
    config: dict[str, JsonValue] = Field(default_factory=dict)


class UpdateProgramRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    config: dict[str, JsonValue]
    name: str | None = Field(default=None, min_length=1)
    expected_version: int | None = Field(default=None, ge=1)


class AdoptRevisionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    child_program_id: UUID
    target_revision: int = Field(ge=1)


def _translate_error(exc: Exception) -> HTTPException:
    if isinstance(exc, (ProgramNotFoundError, RevisionNotFoundError)):
        return HTTPException(status_code=404, detail=str(exc))
    if isinstance(exc, (ProgramAccessError, MediationContainmentError, PolicyDeniedError)):
        return HTTPException(status_code=403, detail=str(exc))
    if isinstance(exc, ProgramVersionConflictError):
        return HTTPException(status_code=409, detail=str(exc))
    if isinstance(
        exc,
        (
            UnknownDescriptorError,
            ShapeRuleError,
            ProgramValidationError,
            RevisionDriftError,
            ValueError,
        ),
    ):
        return HTTPException(status_code=422, detail=str(exc))
    raise exc


def _require_publisher(
    services: Annotated[HttpServices, Depends(get_services)],
) -> ProgramPublishService:
    if services.program_publisher is None:
        raise HTTPException(status_code=503, detail="Program publisher is not configured")
    return services.program_publisher


def _require_store(
    services: Annotated[HttpServices, Depends(get_services)],
) -> ProgramStore:
    if services.programs is None:
        raise HTTPException(status_code=503, detail="Program store is not configured")
    return services.programs


router = APIRouter(prefix="/api/programs", tags=["programs"])
occurrences_router = APIRouter(prefix="/api/executions", tags=["executions"])
type Caller = Annotated[Identity, Depends(authenticated)]


@router.get("", response_model=list[ProgramDraftRecord])
async def list_programs(
    caller: Caller,
    publisher: Annotated[ProgramPublishService, Depends(_require_publisher)],
) -> list[ProgramDraftRecord]:
    return list(await publisher.list_drafts(owner_key(caller)))


@router.post("", response_model=ProgramDraftRecord, status_code=201)
async def create_program(
    body: CreateProgramRequest,
    caller: Caller,
    publisher: Annotated[ProgramPublishService, Depends(_require_publisher)],
) -> ProgramDraftRecord:
    try:
        return await publisher.create_draft(
            owner_key(caller),
            name=body.name,
            coordinator_key=body.coordinator_key,
            config=body.config,
        )
    except Exception as exc:
        raise _translate_error(exc) from None


async def _resolve_observation_owner(
    services: HttpServices, execution_id: str, caller: Identity
) -> str:
    observer = owner_key(caller)
    if services.admissions is None:
        return observer
    candidates = [execution_id]
    root_id = execution_id.split(":", 1)[0]
    if root_id != execution_id:
        candidates.append(root_id)
    for candidate in candidates:
        try:
            rec = await services.admissions.get_observable_record(
                candidate, tenant_id=DEFAULT_TENANT_ID, observer_id=observer
            )
            return rec.principal_id
        except AdmissionNotFoundError:
            continue
        except AdmissionDeniedError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from None
    return observer


def _resolve_event_lookup(services: HttpServices) -> EventLookup | None:
    if services.event_lookup is not None:
        return services.event_lookup
    bound = getattr(services.occurrence_lookup, "__self__", None)
    if isinstance(bound, OccurrenceRegistry):
        return bound.lookup_events
    return None


@occurrences_router.get("/{execution_id:path}/occurrences", response_model=OccurrenceCursorPage)
async def list_execution_occurrences(
    execution_id: str,
    caller: Caller,
    services: Annotated[HttpServices, Depends(get_services)],
    after_cursor: Annotated[int, Query(ge=0)] = 0,
    limit: Annotated[int, Query(ge=1, le=1000)] = 100,
) -> OccurrenceCursorPage:
    """C8 resumable step.uid#visit occurrence cursor endpoint."""
    if services.occurrence_lookup is None:
        raise HTTPException(status_code=503, detail="Occurrence lookup is not configured")
    lookup_owner = await _resolve_observation_owner(services, execution_id, caller)
    page = await services.occurrence_lookup(
        execution_id, lookup_owner, after_cursor=after_cursor, limit=limit
    )
    if page is None:
        raise HTTPException(status_code=404, detail=f"Execution {execution_id!r} not found")
    return page


@occurrences_router.get("/{execution_id:path}/events", response_model=ExecutionEventPage)
async def list_execution_events(
    execution_id: str,
    caller: Caller,
    services: Annotated[HttpServices, Depends(get_services)],
    after_cursor: Annotated[int, Query(ge=0)] = 0,
    limit: Annotated[int, Query(ge=1, le=1000)] = 200,
) -> ExecutionEventPage:
    """C8 resumable recorded execution event stream (local registry + remote AttemptGateway)."""
    event_lookup = _resolve_event_lookup(services)
    if event_lookup is None and services.attempt_gateway is None:
        raise HTTPException(status_code=503, detail="Execution event stream is not configured")
    lookup_owner = await _resolve_observation_owner(services, execution_id, caller)
    local_page = (
        await event_lookup(execution_id, lookup_owner, after_cursor=after_cursor, limit=limit)
        if event_lookup is not None
        else None
    )
    if local_page is not None and (local_page.events or services.attempt_gateway is None):
        return local_page
    if services.attempt_gateway is not None:
        gw_rows = await services.attempt_gateway.list_events_for_execution(execution_id)
        if gw_rows:
            projected = [
                ExecutionEventRecord(
                    cursor=idx,
                    execution_id=execution_id,
                    occurrence_key=call_key,
                    call_key=call_key,
                    event_type=ev.event_type,
                    delivery=ev.delivery,
                    payload=ev.payload,
                    emitted_epoch_ms=emitted_ms,
                )
                for idx, (call_key, ev, emitted_ms) in enumerate(gw_rows, start=1)
            ]
            filtered = [row for row in projected if row.cursor > after_cursor]
            page_items = tuple(filtered[:limit])
            return ExecutionEventPage(
                execution_id=execution_id,
                events=page_items,
                base_cursor=projected[0].cursor,
                next_cursor=page_items[-1].cursor if page_items else None,
                has_more=len(filtered) > limit,
                gap_detected=False,
            )
    if local_page is not None:
        return local_page
    raise HTTPException(status_code=404, detail=f"Execution {execution_id!r} not found")


@router.get("/{program_id}", response_model=ProgramDraftRecord)
async def get_program(
    program_id: UUID,
    caller: Caller,
    publisher: Annotated[ProgramPublishService, Depends(_require_publisher)],
) -> ProgramDraftRecord:
    try:
        return await publisher.get_draft(program_id, owner_key(caller))
    except Exception as exc:
        raise _translate_error(exc) from None


@router.put("/{program_id}", response_model=ProgramDraftRecord)
async def update_program(
    program_id: UUID,
    body: UpdateProgramRequest,
    caller: Caller,
    publisher: Annotated[ProgramPublishService, Depends(_require_publisher)],
) -> ProgramDraftRecord:
    try:
        return await publisher.update_draft(
            program_id,
            owner_key(caller),
            config=body.config,
            name=body.name,
            expected_version=body.expected_version,
        )
    except Exception as exc:
        raise _translate_error(exc) from None


@router.delete("/{program_id}", status_code=204)
async def delete_program(
    program_id: UUID,
    caller: Caller,
    publisher: Annotated[ProgramPublishService, Depends(_require_publisher)],
    expected_version: Annotated[int | None, Query(ge=1)] = None,
) -> Response:
    try:
        await publisher.delete_draft(
            program_id, owner_key(caller), expected_version=expected_version
        )
    except Exception as exc:
        raise _translate_error(exc) from None
    return Response(status_code=204)


@router.post("/{program_id}/publish", response_model=StoredRevisionRecord, status_code=201)
async def publish_program(
    program_id: UUID,
    caller: Caller,
    publisher: Annotated[ProgramPublishService, Depends(_require_publisher)],
) -> StoredRevisionRecord:
    try:
        return await publisher.publish(program_id, owner_key(caller))
    except Exception as exc:
        raise _translate_error(exc) from None


@router.post("/{program_id}/republish", response_model=StoredRevisionRecord, status_code=201)
async def republish_program(
    program_id: UUID,
    caller: Caller,
    publisher: Annotated[ProgramPublishService, Depends(_require_publisher)],
) -> StoredRevisionRecord:
    try:
        return await publisher.republish(program_id, owner_key(caller))
    except Exception as exc:
        raise _translate_error(exc) from None


@router.post("/{program_id}/adopt-revision", response_model=ProgramDraftRecord)
async def adopt_child_revision(
    program_id: UUID,
    body: AdoptRevisionRequest,
    caller: Caller,
    publisher: Annotated[ProgramPublishService, Depends(_require_publisher)],
) -> ProgramDraftRecord:
    try:
        return await publisher.adopt_child_revision(
            program_id,
            owner_key(caller),
            child_program_id=body.child_program_id,
            target_revision=body.target_revision,
        )
    except Exception as exc:
        raise _translate_error(exc) from None


@router.get("/{program_id}/revisions", response_model=list[StoredRevisionRecord])
async def list_program_revisions(
    program_id: UUID,
    caller: Caller,
    publisher: Annotated[ProgramPublishService, Depends(_require_publisher)],
    store: Annotated[ProgramStore, Depends(_require_store)],
) -> list[StoredRevisionRecord]:
    try:
        await publisher.get_draft(program_id, owner_key(caller))
        return list(await store.list_revisions(program_id))
    except Exception as exc:
        raise _translate_error(exc) from None


@router.get("/{program_id}/revisions/{revision}", response_model=StoredRevisionRecord)
async def get_program_revision(
    program_id: UUID,
    revision: int,
    caller: Caller,
    store: Annotated[ProgramStore, Depends(_require_store)],
) -> StoredRevisionRecord:
    rec = await store.get_revision(program_id, revision)
    if rec is None:
        raise HTTPException(status_code=404, detail=f"Revision {program_id}@{revision} not found")
    if rec.owner_id != owner_key(caller):
        raise HTTPException(status_code=403, detail="Access denied")
    return rec


@router.get("/{program_id}/revisions/{revision}/drift", response_model=DriftReport)
async def inspect_revision_drift(
    program_id: UUID,
    revision: int,
    caller: Caller,
    publisher: Annotated[ProgramPublishService, Depends(_require_publisher)],
) -> DriftReport:
    try:
        return await publisher.detect_drift(program_id, revision, owner_key(caller))
    except Exception as exc:
        raise _translate_error(exc) from None
