"""Slim worker composition root & shared DP3-DP9 core execution stack (no HTTP auth or cron)."""

import asyncio
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass
from typing import Any

from pymongo import AsyncMongoClient
from pymongo.asynchronous.database import AsyncDatabase

from lumora.admissions.subscriptions import SubscriptionPrincipalAuthorizer, SubscriptionStore
from lumora.bootstrap.settings.platform_settings import PlatformSettings, StorageKind
from lumora.bootstrap.v4 import (
    V4Dp7Services,
    V4Dp9Services,
    V4ResourceServices,
    compose_v4_dp7,
    compose_v4_dp9,
    compose_v4_resources,
    compose_v4_subscription_store,
)
from lumora.bootstrap.worker_context import WorkerRuntimeServices
from lumora.executions.adapters.run_engine.outbound.profiles import RunEngineProfileRegistry
from lumora.executions.gateway import AttemptStateStore, InMemoryAttemptStateStore
from lumora.executions.gateway.adapters import (
    ArtifactWorkflowCredentialAdapter,
    InMemoryArtifactWorkflowRepository,
)
from lumora.executions.gateway.adapters.dispatch_store import (
    AttemptDispatchStore,
    InMemoryAttemptDispatchStore,
)
from lumora.executions.gateway.adapters.dispatcher import ZeroVaultExecutionDispatcher
from lumora.executions.gateway.adapters.mongo_dispatch_store import MongoAttemptDispatchStore
from lumora.executions.gateway.adapters.mongo_store import MongoAttemptStateStore
from lumora.executions.gateway.adapters.profile_resolver import LumoraProfileResolver
from lumora.executions.gateway.adapters.run_engine_envelope import LumoraAttemptEnvelopeProvider
from lumora.infrastructure.clients.adapters.redis import owned_redis
from lumora.policy import AdmissionPolicy, PolicyConfig, default_policy_presets
from lumora.programs.adapters.mongo_blobs import MongoBlobStore
from lumora.programs.adapters.mongo_occurrences import MongoOccurrenceStore
from lumora.programs.adapters.mongo_store import MongoProgramStore
from lumora.programs.blobs import BlobStore, FileBlobStore, InMemoryBlobStore
from lumora.programs.occurrences import OccurrenceRegistry
from lumora.programs.store import InMemoryProgramStore, ProgramStore
from lumora.resources.adapters.http_pool import DestinationPolicy
from lumora.services.access.adapters.mongo.artifact_workflow_access import (
    MongoArtifactWorkflowRepository,
)
from lumora.services.artifacts.workflow_access import ArtifactWorkflowRepository


@dataclass(frozen=True)
class CoreExecutionStack:
    """Shared DP3-DP9 execution services used by both Control Plane API and Temporal workers."""

    mongo_client: AsyncMongoClient[dict[str, Any]] | None
    database: AsyncDatabase[dict[str, Any]] | None
    v4_resources: V4ResourceServices
    profile_registry: RunEngineProfileRegistry
    admission_policy: AdmissionPolicy
    program_store: ProgramStore
    occurrence_registry: OccurrenceRegistry
    occurrence_store: MongoOccurrenceStore | None
    blob_store: BlobStore
    sub_store: SubscriptionStore
    dp7: V4Dp7Services
    dp9_state_store: AttemptStateStore
    artifact_wf_adapter: ArtifactWorkflowCredentialAdapter
    dp9: V4Dp9Services
    dispatch_store: AttemptDispatchStore
    envelope_provider: LumoraAttemptEnvelopeProvider
    profile_resolver: LumoraProfileResolver
    remote_dispatcher: ZeroVaultExecutionDispatcher


async def _build_dp9_state_store(
    database: AsyncDatabase[dict[str, Any]] | None,
) -> AttemptStateStore:
    if database is not None:
        mongo_gw_state = MongoAttemptStateStore(database)
        await mongo_gw_state.initialize()
        return mongo_gw_state
    return InMemoryAttemptStateStore()


async def _build_dp9_dispatch_store(
    database: AsyncDatabase[dict[str, Any]] | None,
) -> AttemptDispatchStore:
    if database is not None:
        mongo_dispatch = MongoAttemptDispatchStore(database)
        await mongo_dispatch.initialize()
        return mongo_dispatch
    return InMemoryAttemptDispatchStore()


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


def _build_blob_store(
    settings: PlatformSettings, database: AsyncDatabase[dict[str, Any]] | None
) -> BlobStore:
    if database is not None:
        return MongoBlobStore(database)
    if settings.artifact_directory is not None:
        return FileBlobStore(settings.artifact_directory / ".blobs")
    return InMemoryBlobStore()


async def _build_stores(
    settings: PlatformSettings,
    database: AsyncDatabase[dict[str, Any]] | None,
) -> tuple[ProgramStore, OccurrenceRegistry, MongoOccurrenceStore | None, BlobStore]:
    program_store: ProgramStore
    if database is not None:
        mongo_programs = MongoProgramStore(database)
        await mongo_programs.initialize()
        program_store = mongo_programs
    else:
        program_store = InMemoryProgramStore()
    occurrence_registry = OccurrenceRegistry()
    occurrence_store: MongoOccurrenceStore | None = None
    if database is not None:
        occurrence_store = MongoOccurrenceStore(database)
        await occurrence_store.initialize()
    return (
        program_store,
        occurrence_registry,
        occurrence_store,
        _build_blob_store(settings, database),
    )


async def compose_core_execution_stack(
    settings: PlatformSettings, resources: AsyncExitStack
) -> CoreExecutionStack:
    """Assemble shared execution stores, AttemptGateway, RE-09b/RE-11 adapters & BlobStore."""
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
    profile_registry = await asyncio.to_thread(
        RunEngineProfileRegistry.from_runner_configs,
        settings.execution_profiles,
        default_profile=settings.default_execution_profile,
        policy_files=settings.execution_policy_files,
        access_policy=settings.profile_access,
    )
    admission_policy = AdmissionPolicy(
        v4_resources.catalog, config=PolicyConfig(extra_presets=default_policy_presets()),
        profile_lookup=profile_registry.catalog,
    )
    program_store, occurrence_registry, occurrence_store, blob_store = await _build_stores(
        settings, database
    )
    redis_url = settings.redis_url.get_secret_value().strip()
    redis_client = (
        await resources.enter_async_context(owned_redis(redis_url))
        if settings.storage == StorageKind.MONGO and redis_url
        else None
    )
    sub_store = await compose_v4_subscription_store(database=database)
    dp7 = await compose_v4_dp7(
        v4_resources=v4_resources, program_store=program_store, database=database,
        redis=redis_client, authorizer=SubscriptionPrincipalAuthorizer(sub_store),
        policy_hook=admission_policy, profile_catalog=profile_registry.catalog,
        occurrence_registry=occurrence_registry, allow_remote_connections=True,
    )
    dp9_state_store = await _build_dp9_state_store(database)
    artifact_wf_adapter = await _build_artifact_workflow_adapter(
        settings, database, dp7.admission_store, dp9_state_store
    )
    raw_key = settings.attempt_token_signing_key.get_secret_value().strip()
    dp9 = await compose_v4_dp9(
        v4_resources=v4_resources, program_store=program_store, dp7=dp7, database=database,
        state_store=dp9_state_store, policy=admission_policy,
        signing_key=raw_key.encode("utf-8") if raw_key else None,
        gateway_url=settings.attempt_gateway_url,
        workflow_credential_issuers={artifact_wf_adapter.purpose: artifact_wf_adapter},
        blob_store=blob_store,
    )
    dispatch_store = await _build_dp9_dispatch_store(database)
    envelope_provider = LumoraAttemptEnvelopeProvider(
        dp9.attempt_gateway, dispatch_store=dispatch_store
    )
    profile_resolver = LumoraProfileResolver(
        profile_registry=profile_registry, dispatch_store=dispatch_store,
        admission_store=dp7.admission_store,
    )
    remote_dispatcher = ZeroVaultExecutionDispatcher(
        admission_store=dp7.admission_store, program_store=program_store,
        gateway=dp9.attempt_gateway, envelope_provider=envelope_provider,
        budget_ledger=dp7.budget_ledger, work_budgets=dp7.work_budgets,
        catalog=v4_resources.catalog, occurrence_registry=occurrence_registry,
        occurrence_store=occurrence_store, profile_registry=profile_registry,
    )
    resources.callback(remote_dispatcher.close)
    resources.push_async_callback(dp7.execution_runner.close)
    return CoreExecutionStack(
        mongo_client=mongo_client, database=database, v4_resources=v4_resources,
        profile_registry=profile_registry, admission_policy=admission_policy,
        program_store=program_store, occurrence_registry=occurrence_registry,
        occurrence_store=occurrence_store, blob_store=blob_store, sub_store=sub_store,
        dp7=dp7, dp9_state_store=dp9_state_store, artifact_wf_adapter=artifact_wf_adapter,
        dp9=dp9, dispatch_store=dispatch_store, envelope_provider=envelope_provider,
        profile_resolver=profile_resolver, remote_dispatcher=remote_dispatcher,
    )


@asynccontextmanager
async def compose_worker(settings: PlatformSettings) -> AsyncIterator[WorkerRuntimeServices]:
    """Slim Temporal worker composition root without HTTP auth, cron loop, or API-only services."""
    async with AsyncExitStack() as resources:
        core = await compose_core_execution_stack(settings, resources)
        yield WorkerRuntimeServices(
            remote_dispatcher=core.remote_dispatcher,
            envelope_provider=core.envelope_provider,
            profile_registry=core.profile_registry,
            profile_resolver=core.profile_resolver,
            gateway=core.dp9.attempt_gateway,
            blob_store=core.blob_store,
            gateway_url=settings.attempt_gateway_url,
            loop=asyncio.get_running_loop(),
            catalog=core.v4_resources.catalog,
            resource_store=core.v4_resources.store,
        )
