"""Control-Plane composition root assembling v4 Catalog, Resources, and retained services."""

from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, asynccontextmanager
from typing import Any

from fastapi import Request
from pymongo import AsyncMongoClient
from pymongo.asynchronous.database import AsyncDatabase

from lumora.api.authentication import SessionAuthenticator
from lumora.api.dependencies import Authenticator, HttpServices
from lumora.bootstrap.administration import build_administration_services
from lumora.bootstrap.settings.platform_settings import (
    AuthenticationKind,
    PlatformSettings,
    StorageKind,
)
from lumora.bootstrap.v4 import compose_v4_resources
from lumora.resources.adapters.http_pool import DestinationPolicy
from lumora.services.artifacts.adapters.filesystem import FileArtifactRepository
from lumora.services.artifacts.service import ArtifactService
from lumora.services.identity.domain import Identity


def _authenticator(settings: PlatformSettings) -> Authenticator:
    if settings.authentication == AuthenticationKind.DEVELOPMENT:
        identity = Identity.user(settings.development_user)

        async def development(request: Request) -> Identity:
            request.state.authenticated_user = identity.id
            return identity

        return development
    return SessionAuthenticator(
        settings.secret_key.get_secret_value(),
        settings.identity_url,
        settings.internal_auth_token.get_secret_value(),
        timeout=settings.http_timeout,
    )


@asynccontextmanager
async def compose_platform(settings: PlatformSettings) -> AsyncIterator[HttpServices]:
    """Assemble lifespan-owned v4 services and retained Control Plane stores."""
    async with AsyncExitStack() as resources:
        database: AsyncDatabase[dict[str, Any]] | None = None
        mongo_client: AsyncMongoClient[dict[str, Any]] | None = None
        if settings.storage == StorageKind.MONGO:
            mongo_client = AsyncMongoClient(settings.mongo_uri.get_secret_value())
            resources.push_async_callback(mongo_client.close)
            database = mongo_client[settings.mongo_database]

        v4_resources = await resources.enter_async_context(
            compose_v4_resources(
                database=database,
                encryption_key=settings.credential_encryption_key.get_secret_value() or None,
                destination_policy=DestinationPolicy(
                    allowed_hosts=frozenset(settings.allowed_egress_hosts),
                    allow_private_networks=settings.allow_private_egress,
                ),
            )
        )

        artifacts: ArtifactService | None = None
        if settings.artifact_directory is not None:
            artifacts = ArtifactService(
                FileArtifactRepository(settings.artifact_directory),
                max_bytes=settings.artifact_max_bytes,
            )

        configuration = None
        if mongo_client is not None:
            admin = await build_administration_services(mongo_client, settings)
            configuration = admin.configuration

        yield HttpServices(
            authenticate=_authenticator(settings),
            catalog=v4_resources.catalog,
            resources=v4_resources.library,
            resource_probe=v4_resources.probe,
            host_ports=v4_resources.host_ports,
            artifacts=artifacts,
            configuration=configuration,
        )
