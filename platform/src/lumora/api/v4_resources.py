"""v4 FastAPI router for UUID Resources, ?provides=<Port> discovery, and .probe() (DP3, K-12)."""

from collections.abc import Mapping
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from pydantic import BaseModel, ConfigDict, Field, JsonValue

from lumora.api.dependencies import HttpServices, authenticated, get_services
from lumora.catalog import Catalog, TrustTierViolationError, UnknownDescriptorError
from lumora.resources.library import ResourceLibraryPage, ResourceLibraryService
from lumora.resources.probe import ResourceProbeService
from lumora.resources.records import (
    CyclicResourceError,
    DestinationDeniedError,
    ResourceAccessError,
    ResourceDagError,
    ResourceInUseError,
    ResourceNotFoundError,
    ResourcePortMismatchError,
    ResourceProbeUnsupportedError,
    ResourcePublicView,
    ResourceValidationError,
    ResourceVersionConflictError,
)
from lumora.sdk import ProbeResult
from lumora.services.identity.domain import Identity


class CreateV4ResourceRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    type_key: str = Field(alias="type", min_length=1)
    name: str = Field(min_length=1)
    config: dict[str, JsonValue] = Field(default_factory=dict)


class UpdateV4ResourceRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    config: dict[str, JsonValue]
    name: str | None = Field(default=None, min_length=1)
    expected_version: int | None = Field(default=None, ge=1)


class ProbeInlineResourceRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    type_key: str = Field(alias="type", min_length=1)
    config: dict[str, JsonValue] = Field(default_factory=dict)
    timeout_seconds: float = Field(default=10.0, gt=0, le=60.0)


def _owner_key(caller: Identity) -> str:
    """Canonical owner key distinguishing users from teams with identical IDs."""
    return f"{caller.type.value}:{caller.id}"


def _translate_error(exc: Exception) -> HTTPException:
    if isinstance(exc, ResourceNotFoundError):
        return HTTPException(status_code=404, detail=str(exc))
    if isinstance(exc, (ResourceAccessError, TrustTierViolationError, DestinationDeniedError)):
        return HTTPException(status_code=403, detail=str(exc))
    if isinstance(exc, (ResourceVersionConflictError, ResourceInUseError)):
        return HTTPException(status_code=409, detail=str(exc))
    if isinstance(
        exc,
        (
            UnknownDescriptorError,
            ResourceValidationError,
            ResourcePortMismatchError,
            CyclicResourceError,
            ResourceProbeUnsupportedError,
            ResourceDagError,
            ValueError,
        ),
    ):
        return HTTPException(status_code=422, detail=str(exc))
    raise exc


def _require_v4_catalog(services: Annotated[HttpServices, Depends(get_services)]) -> Catalog:
    if services.v4_catalog is None:
        raise HTTPException(status_code=503, detail="v4 Catalog is not configured")
    return services.v4_catalog


def _require_v4_library(
    services: Annotated[HttpServices, Depends(get_services)],
) -> ResourceLibraryService:
    if services.v4_resources is None:
        raise HTTPException(status_code=503, detail="v4 Resource library is not configured")
    return services.v4_resources


def _require_v4_probe(
    services: Annotated[HttpServices, Depends(get_services)],
) -> ResourceProbeService:
    if services.v4_resource_probe is None:
        raise HTTPException(status_code=503, detail="v4 Resource probe service is not configured")
    return services.v4_resource_probe


def _get_v4_host_ports(
    services: Annotated[HttpServices, Depends(get_services)],
) -> Mapping[str, object]:
    return services.v4_host_ports or {}


router = APIRouter(prefix="/api/resources", tags=["v4-resources"])
type Caller = Annotated[Identity, Depends(authenticated)]


@router.get("", response_model=ResourceLibraryPage)
async def list_v4_resources(
    caller: Caller,
    library: Annotated[ResourceLibraryService, Depends(_require_v4_library)],
    provides: str | None = None,
    type_key: Annotated[str | None, Query(alias="type")] = None,
    offset: Annotated[int, Query(ge=0)] = 0,
    limit: Annotated[int, Query(ge=1, le=1000)] = 50,
) -> ResourceLibraryPage:
    try:
        return await library.list(
            _owner_key(caller),
            provides=provides,
            type_key=type_key,
            offset=offset,
            limit=limit,
        )
    except Exception as exc:
        raise _translate_error(exc) from None


@router.get("/types")
async def list_v4_resource_types(
    catalog: Annotated[Catalog, Depends(_require_v4_catalog)],
    provides: str | None = None,
) -> list[dict[str, JsonValue]]:
    try:
        descriptors = (
            catalog.resources_providing(provides) if provides is not None else catalog.resources()
        )
    except Exception as exc:
        raise _translate_error(exc) from None
    return [desc.model_dump(mode="json") for desc in descriptors]


@router.post("", response_model=ResourcePublicView, status_code=201)
async def create_v4_resource(
    body: CreateV4ResourceRequest,
    caller: Caller,
    library: Annotated[ResourceLibraryService, Depends(_require_v4_library)],
) -> ResourcePublicView:
    try:
        return await library.create(
            _owner_key(caller),
            type_key=body.type_key,
            name=body.name,
            config=body.config,
        )
    except Exception as exc:
        raise _translate_error(exc) from None


@router.post("/probe", response_model=ProbeResult)
async def probe_v4_inline(
    body: ProbeInlineResourceRequest,
    caller: Caller,
    probe_service: Annotated[ResourceProbeService, Depends(_require_v4_probe)],
    host_ports: Annotated[Mapping[str, object], Depends(_get_v4_host_ports)],
) -> ProbeResult:
    try:
        return await probe_service.probe_config(
            body.type_key,
            body.config,
            owner_id=_owner_key(caller),
            host_ports=host_ports,
            timeout_seconds=body.timeout_seconds,
        )
    except Exception as exc:
        raise _translate_error(exc) from None


@router.get("/{resource_id}", response_model=ResourcePublicView)
async def get_v4_resource(
    resource_id: UUID,
    caller: Caller,
    library: Annotated[ResourceLibraryService, Depends(_require_v4_library)],
) -> ResourcePublicView:
    try:
        return await library.get(resource_id, owner_id=_owner_key(caller))
    except Exception as exc:
        raise _translate_error(exc) from None


@router.put("/{resource_id}", response_model=ResourcePublicView)
async def update_v4_resource(
    resource_id: UUID,
    body: UpdateV4ResourceRequest,
    caller: Caller,
    library: Annotated[ResourceLibraryService, Depends(_require_v4_library)],
) -> ResourcePublicView:
    try:
        return await library.update(
            resource_id,
            _owner_key(caller),
            config=body.config,
            name=body.name,
            expected_version=body.expected_version,
        )
    except Exception as exc:
        raise _translate_error(exc) from None


@router.delete("/{resource_id}", status_code=204)
async def delete_v4_resource(
    resource_id: UUID,
    caller: Caller,
    library: Annotated[ResourceLibraryService, Depends(_require_v4_library)],
    expected_version: Annotated[int | None, Query(ge=1)] = None,
) -> Response:
    try:
        await library.delete(resource_id, _owner_key(caller), expected_version=expected_version)
    except Exception as exc:
        raise _translate_error(exc) from None
    return Response(status_code=204)


@router.post("/{resource_id}/probe", response_model=ProbeResult)
async def probe_v4_saved(
    resource_id: UUID,
    caller: Caller,
    probe_service: Annotated[ResourceProbeService, Depends(_require_v4_probe)],
    host_ports: Annotated[Mapping[str, object], Depends(_get_v4_host_ports)],
    timeout_seconds: Annotated[float, Query(gt=0, le=60.0)] = 10.0,
) -> ProbeResult:
    try:
        return await probe_service.probe_saved(
            resource_id,
            owner_id=_owner_key(caller),
            host_ports=host_ports,
            timeout_seconds=timeout_seconds,
        )
    except Exception as exc:
        raise _translate_error(exc) from None
