"""Remaining legacy resource sub-routes (snapshot & builtin configuration) retained until M4."""

from typing import Annotated, Any

from fastapi import APIRouter, Depends, Query, Response
from pydantic import BaseModel, ConfigDict, Field, JsonValue

from lumora.api.dependencies import (
    HumanPrincipal,
    authenticated,
    get_resource_snapshots,
    get_resources,
    human_principal,
)
from lumora.elements.construction.snapshots import ResourceSelection, SavedResourceResolver
from lumora.resources.authoring import ResourceAuthoringService
from lumora.resources.domain.builtins import BuiltinUserConfig
from lumora.resources.domain.bundles import ElementBundle
from lumora.resources.domain.categories import ResourceCategory
from lumora.services.identity.domain import Identity

router = APIRouter(prefix="/api/resources", tags=["resources-legacy"], include_in_schema=False)
type Caller = Annotated[Identity, Depends(authenticated)]
type Service = Annotated[ResourceAuthoringService, Depends(get_resources)]


class ConfigureBuiltin(BaseModel):
    model_config = ConfigDict(extra="forbid")
    config: dict[str, JsonValue]
    expected_version: int | None = Field(default=None, ge=0)


@router.post("/snapshot", response_model=ElementBundle)
async def resource_snapshot(
    selection: ResourceSelection,
    principal: Annotated[HumanPrincipal, Depends(human_principal)],
    service: Annotated[SavedResourceResolver, Depends(get_resource_snapshots)],
) -> ElementBundle:
    return await service.bundle(selection, principal.owner)


@router.get("/schema/{category}/{type_key}")
async def resource_schema(
    category: ResourceCategory, type_key: str, service: Service
) -> dict[str, Any]:
    return service.schema(category, type_key)


@router.get("/{rid}/configuration", response_model=BuiltinUserConfig | None)
async def get_configuration(rid: str, caller: Caller, service: Service) -> BuiltinUserConfig | None:
    return await service.configuration(rid, caller)


@router.get("/{rid}/configuration-schema")
async def configuration_schema(rid: str, caller: Caller, service: Service) -> dict[str, Any]:
    return await service.configuration_schema(rid, caller)


@router.patch("/{rid}/configuration", response_model=BuiltinUserConfig)
async def configure_builtin(
    rid: str, request: ConfigureBuiltin, caller: Caller, service: Service
) -> BuiltinUserConfig:
    return await service.configure(
        rid, caller, config=request.config, expected_version=request.expected_version
    )


@router.delete("/{rid}/configuration", status_code=204)
async def reset_configuration(
    rid: str,
    caller: Caller,
    service: Service,
    expected_version: Annotated[int | None, Query(ge=0)] = None,
) -> Response:
    await service.reset_configuration(rid, caller, expected_version=expected_version)
    return Response(status_code=204)
