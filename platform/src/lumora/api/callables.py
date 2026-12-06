"""v4 FastAPI router for schema-driven /api/callables?contract= and Operations discovery (K-12)."""

from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field, JsonValue

from lumora.api.dependencies import HttpServices, get_services
from lumora.catalog import (
    Catalog,
    CoordinatorDescriptor,
    OperationDescriptor,
    ShapeRuleError,
    UnknownDescriptorError,
)
from lumora.sdk import EffectiveShape

router = APIRouter(tags=["callables"])


class EvaluateShapeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    config: dict[str, JsonValue] = Field(default_factory=dict)


def _require_catalog(services: Annotated[HttpServices, Depends(get_services)]) -> Catalog:
    if services.catalog is None:
        raise HTTPException(status_code=503, detail="Catalog is not configured")
    return services.catalog


def _serialize_callable(desc: OperationDescriptor | CoordinatorDescriptor) -> dict[str, JsonValue]:
    raw = desc.model_dump(mode="json")
    raw["kind"] = "operation" if isinstance(desc, OperationDescriptor) else "program"
    return raw


@router.get("/api/callables")
async def list_callables(
    catalog: Annotated[Catalog, Depends(_require_catalog)],
    contract: str | None = None,
    kind: Literal["any", "operation", "program"] = "any",
    include_adapted: bool = False,
) -> list[dict[str, JsonValue]]:
    """Schema-driven picker endpoint: Slot[C] -> ?contract=<C>, ProgramSlot[C] -> &kind=program."""
    try:
        if contract is not None:
            matched = catalog.callables_implementing(
                contract,
                kind=kind,
                include_adapted=include_adapted,
            )
            return [_serialize_callable(item) for item in matched]
    except UnknownDescriptorError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None

    results: list[dict[str, JsonValue]] = []
    if kind in ("any", "operation"):
        results.extend(_serialize_callable(op) for op in catalog.operations())
    if kind in ("any", "program"):
        results.extend(_serialize_callable(coord) for coord in catalog.coordinators())
    return results


@router.get("/api/operations")
async def list_operations(
    catalog: Annotated[Catalog, Depends(_require_catalog)],
    contract: str | None = None,
) -> list[dict[str, JsonValue]]:
    """List installed @operation_type descriptors, optionally filtered by @contract."""
    try:
        if contract is not None:
            ops = catalog.callables_implementing(contract, kind="operation")
            return [op.model_dump(mode="json") for op in ops]
    except UnknownDescriptorError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None
    return [op.model_dump(mode="json") for op in catalog.operations()]


@router.get("/api/operations/{operation_key}")
async def get_operation(
    operation_key: str,
    catalog: Annotated[Catalog, Depends(_require_catalog)],
) -> dict[str, JsonValue]:
    try:
        desc = catalog.operation(operation_key)
    except UnknownDescriptorError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from None
    return desc.model_dump(mode="json")


@router.post("/api/operations/{operation_key}/shape", response_model=EffectiveShape)
async def evaluate_operation_shape(
    operation_key: str,
    body: EvaluateShapeRequest,
    catalog: Annotated[Catalog, Depends(_require_catalog)],
) -> EffectiveShape:
    """Evaluate declarative ShapeRules for an Operation config without executing plugin code."""
    try:
        return catalog.evaluate_shape(operation_key, body.config)
    except UnknownDescriptorError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from None
    except ShapeRuleError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None
