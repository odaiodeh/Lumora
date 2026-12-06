"""Control-Plane composition root assembling v4 Catalog, Resources, and retained services."""

import asyncio
from collections.abc import AsyncIterator, Mapping
from contextlib import AsyncExitStack, asynccontextmanager, suppress
from typing import Any

import httpx
from pymongo import AsyncMongoClient
from pymongo.asynchronous.database import AsyncDatabase

from lumora.admissions.subscriptions import SubscriptionPrincipalAuthorizer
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
from lumora.bootstrap.v4 import (
    compose_v4_dp7,
    compose_v4_dp8,
    compose_v4_dp9,
    compose_v4_resources,
    compose_v4_subscription_store,
)
from lumora.executions.gateway import AttemptStateStore, InMemoryAttemptStateStore
from lumora.executions.gateway.adapters import (
    ArtifactWorkflowCredentialAdapter,
    InMemoryArtifactWorkflowRepository,
    MongoAttemptStateStore,
)
from lumora.executions.gateway.adapters.dispatcher import ZeroVaultExecutionDispatcher
from lumora.executions.gateway.adapters.run_engine_envelope import LumoraAttemptEnvelopeProvider
from lumora.infrastructure.clients.adapters.redis import owned_redis
from lumora.policy import AdmissionPolicy, PolicyConfig, default_policy_presets
from lumora.programs.adapters.mongo_store import MongoProgramStore
from lumora.programs.occurrences import OccurrenceRegistry
from lumora.programs.revisions.publisher import ProgramPublishService
from lumora.programs.store import InMemoryProgramStore, ProgramStore
from lumora.resources.adapters.http_pool import DestinationPolicy
from lumora.services.access.adapters.mongo.artifact_workflow_access import (
    MongoArtifactWorkflowRepository,
)
from lumora.services.access.administrators import AdministratorAccess, AdministratorPolicy
from lumora.services.administration.adapters.mongo.administrators import (
    MongoAdministratorDirectory,
)
from lumora.services.artifacts.adapters.filesystem import FileArtifactRepository
from lumora.services.artifacts.service import ArtifactService
from lumora.services.artifacts.workflow_access import ArtifactWorkflowRepository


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


async def _build_dp9_state_store(
    database: AsyncDatabase[dict[str, Any]] | None,
) -> AttemptStateStore:
    if database is not None:
        mongo_gw_state = MongoAttemptStateStore(database)
        await mongo_gw_state.initialize()
        return mongo_gw_state
    return InMemoryAttemptStateStore()


def _register_cron_loop(
    resources: AsyncExitStack,
    runner: Any,
    *,
    interval_seconds: float,
) -> None:
    if interval_seconds <= 0.0:
        return
    stop_cron = asyncio.Event()
    cron_task = asyncio.create_task(
        runner.run_cron_loop(
            tenant_id="default",
            interval_seconds=interval_seconds,
            stop_event=stop_cron,
        )
    )

    async def _stop_cron_loop() -> None:
        stop_cron.set()
        cron_task.cancel()
        with suppress(asyncio.CancelledError):
            await cron_task

    resources.push_async_callback(_stop_cron_loop)


async def _build_artifact_workflow_adapter(
    settings: PlatformSettings,
    database: AsyncDatabase[dict[str, Any]] | None,
    admission_store: Any,
    state_store: Any,
) -> ArtifactWorkflowCredentialAdapter:
    repo: ArtifactWorkflowRepository
    if database is not None:
        mongo_repo = MongoArtifactWorkflowRepository(database)
        await mongo_repo.initialize()
        repo = mongo_repo
    else:
        repo = InMemoryArtifactWorkflowRepository()
    return ArtifactWorkflowCredentialAdapter(
        repo,
        admission_store=admission_store,
        state_store=state_store,
        max_bytes=settings.artifact_max_bytes,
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
        admission_policy = AdmissionPolicy(
            v4_resources.catalog,
            config=PolicyConfig(extra_presets=default_policy_presets()),
        )
        program_store: ProgramStore
        if database is not None:
            mongo_programs = MongoProgramStore(database)
            await mongo_programs.initialize()
            program_store = mongo_programs
        else:
            program_store = InMemoryProgramStore()
        program_publisher = ProgramPublishService(
            v4_resources.catalog,
            program_store,
            v4_resources.store,
            policy_hook=admission_policy,
        )
        occurrence_registry = OccurrenceRegistry()

        redis_client = None
        redis_url = settings.redis_url.get_secret_value().strip()
        if settings.storage == StorageKind.MONGO and redis_url:
            redis_client = await resources.enter_async_context(owned_redis(redis_url))

        sub_store = await compose_v4_subscription_store(database=database)
        sub_authorizer = SubscriptionPrincipalAuthorizer(sub_store)
        dp7 = await compose_v4_dp7(
            v4_resources=v4_resources,
            program_store=program_store,
            database=database,
            redis=redis_client,
            authorizer=sub_authorizer,
            policy_hook=admission_policy,
            occurrence_registry=occurrence_registry,
            allow_remote_connections=True,
        )
        dp8 = await compose_v4_dp8(
            v4_resources=v4_resources,
            program_store=program_store,
            admissions=dp7.admissions,
            subscription_store=sub_store,
        )
        dp9_state_store = await _build_dp9_state_store(database)
        artifact_wf_adapter = await _build_artifact_workflow_adapter(
            settings, database, dp7.admission_store, dp9_state_store
        )
        raw_signing_key = settings.attempt_token_signing_key.get_secret_value().strip()
        dp9 = await compose_v4_dp9(
            v4_resources=v4_resources,
            program_store=program_store,
            dp7=dp7,
            database=database,
            state_store=dp9_state_store,
            policy=admission_policy,
            signing_key=raw_signing_key.encode("utf-8") if raw_signing_key else None,
            gateway_url=settings.attempt_gateway_url,
            workflow_credential_issuers={artifact_wf_adapter.purpose: artifact_wf_adapter},
        )
        _register_cron_loop(
            resources,
            dp8.trigger_runner,
            interval_seconds=settings.cron_poll_interval_seconds,
        )
        envelope_provider = LumoraAttemptEnvelopeProvider(dp9.attempt_gateway)
        remote_dispatcher = ZeroVaultExecutionDispatcher(
            admission_store=dp7.admission_store,
            program_store=program_store,
            gateway=dp9.attempt_gateway,
            envelope_provider=envelope_provider,
            budget_ledger=dp7.budget_ledger,
            occurrence_registry=occurrence_registry,
        )
        resources.callback(remote_dispatcher.close)
        resources.push_async_callback(dp7.execution_runner.close)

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
            event_lookup=occurrence_registry.lookup_events,
            oauth_apps=dp7.oauth_apps,
            connections=dp7.connections,
            credential_broker=dp7.credential_broker,
            budget_ledger=dp7.budget_ledger,
            budget_operator_access=_budget_operator_access(settings, mongo_client),
            admissions=dp7.admissions,
            execution_runner=dp7.execution_runner,
            subscriptions=dp8.subscriptions,
            subscription_runner=dp8.trigger_runner,
            policy=dp9.policy,
            attempt_gateway=dp9.attempt_gateway,
            envelope_provider=envelope_provider,
            remote_dispatcher=remote_dispatcher,
            host_ports=v4_resources.host_ports,
            artifacts=artifacts,
            artifact_workflow_access=artifact_wf_adapter,
        )
