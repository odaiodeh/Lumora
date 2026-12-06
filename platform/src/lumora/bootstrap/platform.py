"""Control-Plane composition root assembling v4 Catalog, Resources, and retained services."""

from collections.abc import AsyncIterator, Mapping
from contextlib import AsyncExitStack, asynccontextmanager
from typing import Any

import httpx
from pymongo import AsyncMongoClient
from pymongo.asynchronous.database import AsyncDatabase

from lumora.api.authentication import (
    DevelopmentAuthenticator,
    SessionAuthenticator,
    SessionReader,
)
from lumora.api.dependencies import Authenticator, HttpServices
from lumora.bootstrap.settings.platform_settings import (
    AuthenticationKind,
    PlatformSettings,
    StorageKind,
)
from lumora.bootstrap.v4 import compose_v4_dp7, compose_v4_resources
from lumora.infrastructure.clients.adapters.redis import owned_redis
from lumora.programs.adapters.mongo_store import MongoProgramStore
from lumora.programs.occurrences import OccurrenceRegistry
from lumora.programs.revisions.publisher import ProgramPublishService
from lumora.programs.store import InMemoryProgramStore, ProgramStore
from lumora.resources.adapters.http_pool import DestinationPolicy
from lumora.services.access.administrators import AdministratorAccess, AdministratorPolicy
from lumora.services.administration.adapters.mongo.administrators import (
    MongoAdministratorDirectory,
)
from lumora.services.artifacts.adapters.filesystem import FileArtifactRepository
from lumora.services.artifacts.service import ArtifactService


class _EmptySessionReader:
    async def hgetall(self, name: str) -> Mapping[str, str]:
        del name
        return {}


class _BootstrapOnlyAdminDirectory:
    async def usernames(self) -> tuple[str, ...] | None:
        return None


async def _build_authenticator(
    settings: PlatformSettings,
    resources: AsyncExitStack,
) -> Authenticator:
    if settings.authentication == AuthenticationKind.DEVELOPMENT:
        return DevelopmentAuthenticator(settings.development_user)
    http_client = await resources.enter_async_context(
        httpx.AsyncClient(timeout=settings.http_timeout)
    )
    redis_url = settings.redis_url.get_secret_value().strip()
    sessions: SessionReader
    if redis_url:
        sessions = await resources.enter_async_context(
            owned_redis(redis_url, decode_responses=True)
        )
    else:
        sessions = _EmptySessionReader()
    return SessionAuthenticator(
        sessions,
        http_client,
        secret_key=settings.secret_key.get_secret_value(),
        identity_url=settings.identity_url,
        internal_token=settings.internal_auth_token.get_secret_value(),
    )


def _budget_operator_access(
    settings: PlatformSettings,
    mongo_client: AsyncMongoClient[dict[str, Any]] | None,
) -> AdministratorAccess | None:
    if mongo_client is not None:
        directory = MongoAdministratorDirectory(
            mongo_client[settings.admin_config_database],
            settings.admin_config_collection,
        )
        return AdministratorPolicy(directory, bootstrap_users=settings.admin_allowed_users)
    if not settings.admin_allowed_users:
        return None
    return AdministratorPolicy(
        _BootstrapOnlyAdminDirectory(),
        bootstrap_users=settings.admin_allowed_users,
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

        program_store: ProgramStore
        if database is not None:
            mongo_programs = MongoProgramStore(database)
            await mongo_programs.initialize()
            program_store = mongo_programs
        else:
            program_store = InMemoryProgramStore()
        program_publisher = ProgramPublishService(
            v4_resources.catalog, program_store, v4_resources.store
        )
        occurrence_registry = OccurrenceRegistry()

        redis_client = None
        redis_url = settings.redis_url.get_secret_value().strip()
        if settings.storage == StorageKind.MONGO and redis_url:
            redis_client = await resources.enter_async_context(owned_redis(redis_url))

        dp7 = await compose_v4_dp7(
            v4_resources=v4_resources,
            program_store=program_store,
            database=database,
            redis=redis_client,
        )

        artifacts: ArtifactService | None = None
        if settings.artifact_directory is not None:
            artifacts = ArtifactService(
                FileArtifactRepository(settings.artifact_directory),
                max_bytes=settings.artifact_max_bytes,
            )

        authenticator = await _build_authenticator(settings, resources)

        yield HttpServices(
            authenticate=authenticator,
            catalog=v4_resources.catalog,
            resources=v4_resources.library,
            resource_probe=v4_resources.probe,
            programs=program_store,
            program_publisher=program_publisher,
            occurrence_lookup=occurrence_registry.lookup,
            oauth_apps=dp7.oauth_apps,
            connections=dp7.connections,
            credential_broker=dp7.credential_broker,
            budget_ledger=dp7.budget_ledger,
            budget_operator_access=_budget_operator_access(settings, mongo_client),
            admissions=dp7.admissions,
            execution_runner=dp7.execution_runner,
            host_ports=v4_resources.host_ports,
            artifacts=artifacts,
        )
