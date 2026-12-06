"""v4 FastAPI router for OAuth Apps and My Connections 3LO CRUD (DP7a, S-03, S-04)."""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import BaseModel, ConfigDict, Field

from lumora.api.dependencies import HttpServices, authenticated, get_services
from lumora.connections import (
    ConnectionAccessError,
    ConnectionGrantMismatchError,
    ConnectionNeedsReauthError,
    ConnectionNotFoundError,
    ConnectionPublicView,
    ConnectionScopeError,
    ConnectionService,
    ConnectionValidationError,
    OAuthAppNotFoundError,
    OAuthAppPublicView,
    OAuthAppRegistry,
    OAuthAuthorizationStart,
    OAuthInvalidGrantError,
    OAuthProviderError,
    RemoteConnectionPolicyDeniedError,
)
from lumora.services.identity.domain import Identity

DEFAULT_TENANT_ID = "default"


class StartOAuthRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    provider_key: str = Field(min_length=1)
    display_name: str | None = Field(default=None, min_length=1)
    scopes: tuple[str, ...] = ()
    reauthorize_connection_id: UUID | None = None


class CompleteOAuthRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    state: str = Field(min_length=16)
    code: str = Field(min_length=1)


def _owner_key(caller: Identity) -> str:
    return f"{caller.type.value}:{caller.id}"


def _translate_error(exc: Exception) -> HTTPException:
    if isinstance(exc, (OAuthAppNotFoundError, ConnectionNotFoundError)):
        return HTTPException(status_code=404, detail=str(exc))
    if isinstance(exc, (ConnectionAccessError, RemoteConnectionPolicyDeniedError)):
        return HTTPException(status_code=403, detail=str(exc))
    if isinstance(exc, (ConnectionNeedsReauthError, ConnectionGrantMismatchError)):
        return HTTPException(status_code=409, detail=str(exc))
    if isinstance(
        exc,
        (ConnectionValidationError, ConnectionScopeError, OAuthInvalidGrantError, ValueError),
    ):
        return HTTPException(status_code=422, detail=str(exc))
    if isinstance(exc, OAuthProviderError):
        return HTTPException(status_code=502, detail=str(exc))
    raise exc


def _require_apps(
    services: Annotated[HttpServices, Depends(get_services)],
) -> OAuthAppRegistry:
    if services.oauth_apps is None:
        raise HTTPException(status_code=503, detail="OAuth app registry is not configured")
    return services.oauth_apps


def _require_connections(
    services: Annotated[HttpServices, Depends(get_services)],
) -> ConnectionService:
    if services.connections is None:
        raise HTTPException(status_code=503, detail="Connection service is not configured")
    return services.connections


router = APIRouter(prefix="/api/connections", tags=["connections"])
type Caller = Annotated[Identity, Depends(authenticated)]


@router.get("/apps", response_model=list[OAuthAppPublicView])
async def list_oauth_apps(
    apps: Annotated[OAuthAppRegistry, Depends(_require_apps)],
) -> list[OAuthAppPublicView]:
    return list(await apps.list_public())


@router.get("", response_model=list[ConnectionPublicView])
async def list_my_connections(
    caller: Caller,
    connections: Annotated[ConnectionService, Depends(_require_connections)],
    provider_key: str | None = None,
) -> list[ConnectionPublicView]:
    return list(
        await connections.list_connections(
            tenant_id=DEFAULT_TENANT_ID,
            owner_id=_owner_key(caller),
            provider_key=provider_key,
        )
    )


@router.post("/oauth/start", response_model=OAuthAuthorizationStart, status_code=201)
async def start_oauth_connection(
    body: StartOAuthRequest,
    caller: Caller,
    response: Response,
    connections: Annotated[ConnectionService, Depends(_require_connections)],
) -> OAuthAuthorizationStart:
    response.headers["Cache-Control"] = "no-store"
    try:
        return await connections.start_authorization(
            tenant_id=DEFAULT_TENANT_ID,
            owner_id=_owner_key(caller),
            provider_key=body.provider_key,
            display_name=body.display_name,
            scopes=body.scopes,
            reauthorize_connection_id=body.reauthorize_connection_id,
        )
    except Exception as exc:
        raise _translate_error(exc) from None


@router.post("/oauth/callback", response_model=ConnectionPublicView, status_code=201)
async def complete_oauth_connection(
    body: CompleteOAuthRequest,
    caller: Caller,
    response: Response,
    connections: Annotated[ConnectionService, Depends(_require_connections)],
) -> ConnectionPublicView:
    response.headers["Cache-Control"] = "no-store"
    try:
        return await connections.complete_authorization(
            tenant_id=DEFAULT_TENANT_ID,
            owner_id=_owner_key(caller),
            state=body.state,
            code=body.code,
        )
    except Exception as exc:
        raise _translate_error(exc) from None


@router.get("/{connection_id}", response_model=ConnectionPublicView)
async def get_my_connection(
    connection_id: UUID,
    caller: Caller,
    connections: Annotated[ConnectionService, Depends(_require_connections)],
) -> ConnectionPublicView:
    try:
        return await connections.get_connection(
            connection_id, tenant_id=DEFAULT_TENANT_ID, owner_id=_owner_key(caller)
        )
    except Exception as exc:
        raise _translate_error(exc) from None


@router.post("/{connection_id}/revoke", response_model=ConnectionPublicView)
async def revoke_my_connection(
    connection_id: UUID,
    caller: Caller,
    connections: Annotated[ConnectionService, Depends(_require_connections)],
) -> ConnectionPublicView:
    try:
        return await connections.revoke_connection(
            connection_id, tenant_id=DEFAULT_TENANT_ID, owner_id=_owner_key(caller)
        )
    except Exception as exc:
        raise _translate_error(exc) from None


@router.delete("/{connection_id}", status_code=204)
async def delete_my_connection(
    connection_id: UUID,
    caller: Caller,
    connections: Annotated[ConnectionService, Depends(_require_connections)],
) -> Response:
    try:
        await connections.delete_connection(
            connection_id, tenant_id=DEFAULT_TENANT_ID, owner_id=_owner_key(caller)
        )
    except Exception as exc:
        raise _translate_error(exc) from None
    return Response(status_code=204)
