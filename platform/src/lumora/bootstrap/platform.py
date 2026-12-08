"""Control-Plane composition root assembling v4 Catalog, Resources, and retained services."""

import asyncio
from collections.abc import AsyncIterator, Mapping
from contextlib import AsyncExitStack, asynccontextmanager, suppress
from typing import Any

import httpx
from pymongo import AsyncMongoClient
from pymongo.asynchronous.database import AsyncDatabase

from lumora.admissions import AdmittedExecutionRunner
from lumora.api.authentication import (
    DevelopmentAuthenticator,
    SessionAuthenticator,
    SessionReader,
)
from lumora.api.dependencies import Authenticator, HttpServices
from lumora.bootstrap.administration import settings_sections
from lumora.bootstrap.program_launcher import RunEngineProgramLauncher
from lumora.bootstrap.settings.platform_settings import AuthenticationKind, PlatformSettings
from lumora.bootstrap.v4 import compose_v4_dp8
from lumora.bootstrap.worker import compose_core_execution_stack
from lumora.infrastructure.clients.adapters.redis import owned_redis
from lumora.operations import OperationInvoker
from lumora.programs.occurrences import OccurrenceCursorPage
from lumora.programs.revisions.publisher import ProgramPublishService
from lumora.services.access.administrators import AdministratorAccess, AdministratorPolicy
from lumora.services.administration.adapters.mongo.administrators import (
    MongoAdministratorDirectory,
)
from lumora.services.administration.adapters.mongo.settings import MongoSettingsRepository
from lumora.services.administration.service import ConfigurationService
from lumora.services.artifacts.access import ArtifactAccessService
from lumora.services.artifacts.adapters.access import SQLiteArtifactAccessRepository
from lumora.services.artifacts.adapters.filesystem import FileArtifactRepository
from lumora.services.artifacts.service import ArtifactService
from lumora.services.identity.adapters.mongo.consent import MongoConsents
from lumora.services.identity.consent import ConsentService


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


async def _build_admin_and_consents(
    settings: PlatformSettings,
    mongo_client: AsyncMongoClient[dict[str, Any]] | None,
    database: AsyncDatabase[dict[str, Any]] | None,
    admin_access: AdministratorAccess | None,
) -> tuple[ConfigurationService | None, ConsentService | None]:
    if mongo_client is None or database is None or admin_access is None:
        return None, None
    admin_db = mongo_client[settings.admin_config_database]
    settings_repo = MongoSettingsRepository(admin_db[settings.admin_config_collection])
    await settings_repo.initialize()
    configuration = ConfigurationService(
        settings_repo,
        admin_access,
        settings_sections(settings.admin_allowed_users),
    )
    consents = ConsentService(MongoConsents(database))
    return configuration, consents


async def _build_artifact_services(
    settings: PlatformSettings,
) -> tuple[ArtifactService | None, ArtifactAccessService | None]:
    if settings.artifact_directory is None:
        return None, None
    artifacts = ArtifactService(
        FileArtifactRepository(settings.artifact_directory),
        max_bytes=settings.artifact_max_bytes,
    )
    access_repo = SQLiteArtifactAccessRepository(settings.artifact_directory / ".access")
    await access_repo.initialize()
    return artifacts, ArtifactAccessService(access_repo)


@asynccontextmanager
async def compose_platform(settings: PlatformSettings) -> AsyncIterator[HttpServices]:
    """Assemble lifespan-owned v4 Control Plane services over the shared execution stack."""
    async with AsyncExitStack() as resources:
        core = await compose_core_execution_stack(settings, resources)
        program_publisher = ProgramPublishService(
            core.v4_resources.catalog,
            core.program_store,
            core.v4_resources.store,
            policy_hook=core.admission_policy,
            profile_catalog=core.profile_registry.catalog,
        )

        async def _lookup_occurrences(
            execution_id: str,
            owner_id: str,
            *,
            after_cursor: int = 0,
            limit: int = 100,
        ) -> OccurrenceCursorPage | None:
            local_page = await core.occurrence_registry.lookup(
                execution_id, owner_id, after_cursor=after_cursor, limit=limit
            )
            if local_page is not None and local_page.total > 0:
                return local_page
            if core.occurrence_store is not None:
                remote_page = await core.occurrence_store.lookup(
                    execution_id, owner_id, after_cursor=after_cursor, limit=limit
                )
                if remote_page is not None:
                    return remote_page
            return local_page

        dp8 = await compose_v4_dp8(
            v4_resources=core.v4_resources,
            program_store=core.program_store,
            admissions=core.dp7.admissions,
            subscription_store=core.sub_store,
        )
        _register_cron_loop(
            resources,
            dp8.trigger_runner,
            interval_seconds=settings.cron_poll_interval_seconds,
        )
        program_launcher = RunEngineProgramLauncher(
            host_config=settings.host,
            profile_registry=core.profile_registry,
            profile_resolver=core.profile_resolver,
            program_store=core.program_store,
            catalog=core.v4_resources.catalog,
            gateway=core.dp9.attempt_gateway,
            resource_store=core.v4_resources.store,
            envelope_provider=core.envelope_provider,
            remote_dispatcher=core.remote_dispatcher,
            blob_store=core.blob_store,
            gateway_url=settings.attempt_gateway_url,
            occurrence_registry=core.occurrence_registry,
            occurrence_store=core.occurrence_store,
            environment_store_path=settings.environment_store_path,
        )
        execution_runner = AdmittedExecutionRunner(
            admissions=core.dp7.admissions,
            catalog=core.v4_resources.catalog,
            program_store=core.program_store,
            resource_store=core.v4_resources.store,
            invoker=OperationInvoker(
                core.v4_resources.catalog,
                core.v4_resources.store,
                dag_builder=core.v4_resources.dag_builder,
            ),
            budget_ledger=core.dp7.budget_ledger,
            work_budgets=core.dp7.work_budgets,
            occurrence_registry=core.occurrence_registry,
            program_launcher=program_launcher,
        )
        resources.push_async_callback(program_launcher.close)
        resources.push_async_callback(execution_runner.close)

        admin_access = _budget_operator_access(settings, core.mongo_client)
        artifacts, artifact_access = await _build_artifact_services(settings)
        configuration, consents = await _build_admin_and_consents(
            settings, core.mongo_client, core.database, admin_access
        )
        authenticator = await _build_authenticator(settings, resources)

        yield HttpServices(
            authenticate=authenticator,
            catalog=core.v4_resources.catalog,
            resources=core.v4_resources.library,
            resource_probe=core.v4_resources.probe,
            programs=core.program_store,
            program_publisher=program_publisher,
            occurrence_lookup=_lookup_occurrences,
            event_lookup=core.occurrence_registry.lookup_events,
            oauth_apps=core.dp7.oauth_apps,
            connections=core.dp7.connections,
            credential_broker=core.dp7.credential_broker,
            budget_ledger=core.dp7.budget_ledger,
            budget_operator_access=admin_access,
            admissions=core.dp7.admissions,
            execution_runner=execution_runner,
            subscriptions=dp8.subscriptions,
            subscription_runner=dp8.trigger_runner,
            policy=core.dp9.policy,
            attempt_gateway=core.dp9.attempt_gateway,
            envelope_provider=core.envelope_provider,
            remote_dispatcher=core.remote_dispatcher,
            execution_profiles=core.profile_registry.catalog,
            host_ports=core.v4_resources.host_ports,
            artifacts=artifacts,
            artifact_access=artifact_access,
            artifact_workflow_access=core.artifact_wf_adapter,
            configuration=configuration,
            consents=consents,
        )
