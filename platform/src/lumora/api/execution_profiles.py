"""Narrow Control Plane API exposing owner-approved execution profiles (C9)."""

from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException

from lumora.api.dependencies import HttpServices, authenticated, get_services
from lumora.executions.profiles import ExecutionProfileCatalog, ExecutionProfileList
from lumora.services.identity.domain import Identity

router = APIRouter(prefix="/api/execution-profiles", tags=["execution-profiles"])


def _get_profile_catalog(
    services: Annotated[HttpServices, Depends(get_services)],
) -> ExecutionProfileCatalog:
    if services.execution_profiles is None:
        raise HTTPException(status_code=503, detail="Execution profiles are not configured")
    return services.execution_profiles


@router.get("", response_model=ExecutionProfileList)
async def list_execution_profiles(
    caller: Annotated[Identity, Depends(authenticated)],
    profiles: Annotated[ExecutionProfileCatalog, Depends(_get_profile_catalog)],
) -> ExecutionProfileList:
    """List non-secret execution profiles granted to the authenticated owner."""
    return profiles.list_for_owner(caller)
