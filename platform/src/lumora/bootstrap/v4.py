"""Composition helpers for v4 Catalog, ResourceStore, HttpxClientPool, and DP7-DP9 services."""

from collections.abc import AsyncIterator, Iterable, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass
from importlib import import_module
from typing import Any

import httpx
from pymongo.asynchronous.database import AsyncDatabase
from redis.asyncio import Redis

from lumora.admissions import (
    AdmissionPolicyHook,
    AdmissionStore,
    AdmitExecution,
    AdmittedExecutionRunner,
    InMemoryAdmissionStore,
    ProgramExecutionAuthorizer,
)
from lumora.admissions.adapters.mongo_store import MongoAdmissionStore
from lumora.admissions.subscriptions import (
    InMemorySubscriptionStore,
    SubscriptionPrincipalAuthorizer,
    SubscriptionService,
    SubscriptionStore,
    SubscriptionTriggerRunner,
)
from lumora.admissions.subscriptions.adapters import MongoSubscriptionStore
from lumora.bootstrap.settings.plugins import DEFAULT_PLUGINS
from lumora.budgets import BudgetLedger, InMemoryBudgetLedger
from lumora.budgets.adapters.mongo_ledger import MongoBudgetLedger
from lumora.catalog import Catalog, ManifestVerifier
from lumora.connections import (
    ConnectionService,
    ConnectionStore,
    CredentialBroker,
    InMemoryConnectionStore,
    InMemoryOAuthAppStore,
    InMemoryOAuthStateStore,
    InMemorySingleFlightLock,
    OAuthAppRegistry,
    OAuthAppStore,
    OAuthStateStore,
    OAuthTokenClient,
    SingleFlightLock,
)
from lumora.connections.adapters.http_token_client import HttpxOAuthTokenClient
from lumora.connections.adapters.mongo_store import (
    MongoConnectionStore,
    MongoOAuthAppStore,
    MongoOAuthStateStore,
)
from lumora.connections.adapters.redis_lock import RedisSingleFlightLock
from lumora.executions.adapters.mongo.work_budgets import MongoWorkBudgets
from lumora.executions.gateway import (
    AttemptGateway,
    AttemptStateStore,
    AttemptTokenSigner,
    EgressAuthProxy,
    InMemoryAttemptStateStore,
    WorkflowCredentialIssuerPort,
)
from lumora.executions.gateway.adapters.mongo_store import MongoAttemptStateStore
from lumora.operations import OperationInvoker
from lumora.policy import (
    AdmissionPolicy,
    PolicyConfig,
    TieredPluginLoader,
    default_policy_presets,
)
from lumora.programs import CORE_PROGRAMS_PLUGIN
from lumora.programs.occurrences import OccurrenceRegistry
from lumora.programs.store import ProgramStore
from lumora.resources.adapters.http_pool import DestinationPolicy, HttpxClientPool
from lumora.resources.adapters.mongo_store import MongoResourceStore
from lumora.resources.adapters.secret_cipher import FernetSecretCipher
from lumora.resources.adapters.ssh_transport import SubprocessSshTransport
from lumora.resources.builder import ResourceDagBuilder
from lumora.resources.library import ResourceLibraryService
from lumora.resources.probe import ResourceProbeService
from lumora.resources.secrets import SecretCipher
from lumora.resources.store import (
    InMemoryResourceStore,
    ResourceStore,
)
from lumora.sdk import HttpClientPool, Plugin, SshTransport, get_host_port_metadata
from plugins.human_review.plugin import ReviewDecisionLedger, ReviewDecisionStore


@dataclass(frozen=True)
class V4ResourceServices:
    """Composed v4 Catalog, Resource library, probe service, and worker-lifetime host ports."""

    catalog: Catalog
    store: ResourceStore
    cipher: SecretCipher
    dag_builder: ResourceDagBuilder
    library: ResourceLibraryService
    probe: ResourceProbeService
    http_pool: HttpxClientPool
    host_ports: Mapping[str, object]


@dataclass(frozen=True)
class V4Dp7Services:
    """Composed DP7 Connections, BudgetLedger, and AdmitExecution services (M5)."""

    oauth_apps: OAuthAppRegistry
    connections: ConnectionService
    credential_broker: CredentialBroker
    budget_ledger: BudgetLedger
    admission_store: AdmissionStore
    admissions: AdmitExecution
    execution_runner: AdmittedExecutionRunner


@dataclass(frozen=True)
class V4Dp8Services:
    """Composed DP8 SubscriptionStore, Service, Authorizer, and TriggerRunner (M6)."""

    subscription_store: SubscriptionStore
    subscriptions: SubscriptionService
    authorizer: SubscriptionPrincipalAuthorizer
    trigger_runner: SubscriptionTriggerRunner


@dataclass(frozen=True)
class V4Dp9Services:
    """Composed DP9 AdmissionPolicy, TieredPluginLoader, AttemptGateway & EgressAuthProxy (M6)."""

    policy: AdmissionPolicy
    plugin_loader: TieredPluginLoader
    signer: AttemptTokenSigner
    state_store: AttemptStateStore
    egress_proxy: EgressAuthProxy
    attempt_gateway: AttemptGateway


def build_v4_catalog(modules: Iterable[str] = DEFAULT_PLUGINS) -> Catalog:
    """Load and validate all installed Tier-1 v4 Plugin manifests."""
    catalog = Catalog()
    catalog.register_plugin(CORE_PROGRAMS_PLUGIN)
    for module_name in dict.fromkeys(modules):
        module = import_module(module_name)
        plugin = getattr(module, "PLUGIN", None)
        if not isinstance(plugin, Plugin):
            raise ValueError(f"Plugin module {module_name!r} does not export PLUGIN")
        catalog.register_plugin(plugin)
    catalog.validate()
    return catalog


@asynccontextmanager
async def compose_v4_resources(
    *,
    database: AsyncDatabase[dict[str, Any]] | None = None,
    encryption_key: str | None = None,
    plugin_modules: Iterable[str] = DEFAULT_PLUGINS,
    destination_policy: DestinationPolicy | None = None,
    http_transport: httpx.AsyncBaseTransport | None = None,
    sandbox_ssh_enabled: bool = False,
) -> AsyncIterator[V4ResourceServices]:
    """Assemble and manage the lifecycle of v4 Resource services and worker-lifetime host ports."""
    catalog = build_v4_catalog(plugin_modules)
    if database is not None and not (encryption_key and encryption_key.strip()):
        raise ValueError(
            "Persistent MongoResourceStore requires an explicit credential_encryption_key"
        )
    cipher = FernetSecretCipher(key=encryption_key)
    store: ResourceStore
    if database is not None:
        mongo_store = MongoResourceStore(database)
        await mongo_store.initialize()
        store = mongo_store
    else:
        store = InMemoryResourceStore()

    policy = destination_policy or DestinationPolicy()
    async with HttpxClientPool(
        destination_policy=policy,
        transport=http_transport,
    ) as http_pool:
        ssh_transport = SubprocessSshTransport(
            destination_policy=policy,
            sandbox_enabled=sandbox_ssh_enabled,
        )
        host_ports: dict[str, object] = {
            get_host_port_metadata(HttpClientPool).key: http_pool,
            get_host_port_metadata(SshTransport).key: ssh_transport,
            get_host_port_metadata(ReviewDecisionStore).key: ReviewDecisionLedger(),
        }
        dag_builder = ResourceDagBuilder(catalog, store, cipher=cipher)
        library = ResourceLibraryService(catalog, store, cipher=cipher)
        probe = ResourceProbeService(catalog, store, cipher=cipher)
        yield V4ResourceServices(
            catalog=catalog,
            store=store,
            cipher=cipher,
            dag_builder=dag_builder,
            library=library,
            probe=probe,
            http_pool=http_pool,
            host_ports=host_ports,
        )


async def compose_v4_subscription_store(
    *,
    database: AsyncDatabase[dict[str, Any]] | None = None,
) -> SubscriptionStore:
    """Create and initialize the DP8 SubscriptionStore (MongoDB or InMemory)."""
    if database is not None:
        m_subs = MongoSubscriptionStore(database)
        await m_subs.initialize()
        return m_subs
    return InMemorySubscriptionStore()


async def compose_v4_dp7(
    *,
    v4_resources: V4ResourceServices,
    program_store: ProgramStore,
    database: AsyncDatabase[dict[str, Any]] | None = None,
    redis: Redis | None = None,
    token_client: OAuthTokenClient | None = None,
    authorizer: ProgramExecutionAuthorizer | None = None,
    policy_hook: AdmissionPolicyHook | None = None,
    occurrence_registry: OccurrenceRegistry | None = None,
    allow_remote_connections: bool = False,
) -> V4Dp7Services:
    """Assemble DP7 OAuthAppRegistry, ConnectionService, CredentialBroker, BudgetLedger & Admit."""
    app_store: OAuthAppStore
    state_store: OAuthStateStore
    conn_store: ConnectionStore
    budget_ledger: BudgetLedger
    admission_store: AdmissionStore
    work_budgets: MongoWorkBudgets | None = None

    if database is not None:
        m_apps = MongoOAuthAppStore(database)
        m_states = MongoOAuthStateStore(database)
        m_conns = MongoConnectionStore(database)
        m_budgets = MongoBudgetLedger(database)
        m_admissions = MongoAdmissionStore(database)
        await m_apps.initialize()
        await m_states.initialize()
        await m_conns.initialize()
        await m_budgets.initialize()
        await m_admissions.initialize()
        app_store, state_store, conn_store = m_apps, m_states, m_conns
        budget_ledger, admission_store = m_budgets, m_admissions
        work_budgets = MongoWorkBudgets(database)
    else:
        app_store = InMemoryOAuthAppStore()
        state_store = InMemoryOAuthStateStore()
        conn_store = InMemoryConnectionStore()
        budget_ledger = InMemoryBudgetLedger()
        admission_store = InMemoryAdmissionStore()

    lock: SingleFlightLock = (
        RedisSingleFlightLock(redis) if redis is not None else InMemorySingleFlightLock()
    )
    client: OAuthTokenClient = token_client or HttpxOAuthTokenClient()
    oauth_apps = OAuthAppRegistry(app_store, v4_resources.cipher)
    connections = ConnectionService(
        apps=oauth_apps,
        store=conn_store,
        state_store=state_store,
        token_client=client,
        cipher=v4_resources.cipher,
    )
    broker = CredentialBroker(
        apps=oauth_apps,
        store=conn_store,
        lock=lock,
        token_client=client,
        cipher=v4_resources.cipher,
    )
    admissions = AdmitExecution(
        catalog=v4_resources.catalog,
        program_store=program_store,
        resource_store=v4_resources.store,
        admission_store=admission_store,
        connections=connections,
        credential_broker=broker,
        budget_ledger=budget_ledger,
        work_budgets=work_budgets,
        authorizer=authorizer,
        policy_hook=policy_hook,
        allow_remote_connections=allow_remote_connections,
    )
    execution_runner = AdmittedExecutionRunner(
        admissions=admissions,
        catalog=v4_resources.catalog,
        program_store=program_store,
        resource_store=v4_resources.store,
        invoker=OperationInvoker(
            v4_resources.catalog, v4_resources.store, dag_builder=v4_resources.dag_builder
        ),
        budget_ledger=budget_ledger,
        work_budgets=work_budgets,
        occurrence_registry=occurrence_registry,
    )
    return V4Dp7Services(
        oauth_apps=oauth_apps,
        connections=connections,
        credential_broker=broker,
        budget_ledger=budget_ledger,
        admission_store=admission_store,
        admissions=admissions,
        execution_runner=execution_runner,
    )


async def compose_v4_dp8(
    *,
    v4_resources: V4ResourceServices,
    program_store: ProgramStore,
    admissions: AdmitExecution,
    database: AsyncDatabase[dict[str, Any]] | None = None,
    subscription_store: SubscriptionStore | None = None,
) -> V4Dp8Services:
    """Assemble DP8 SubscriptionStore, SubscriptionService, Authorizer, and TriggerRunner (M6)."""
    sub_store = (
        subscription_store
        if subscription_store is not None
        else await compose_v4_subscription_store(database=database)
    )
    authorizer = SubscriptionPrincipalAuthorizer(sub_store)
    subscriptions = SubscriptionService(
        store=sub_store,
        admissions=admissions,
        program_store=program_store,
        cipher=v4_resources.cipher,
    )
    trigger_runner = SubscriptionTriggerRunner(store=sub_store, subscriptions=subscriptions)
    return V4Dp8Services(
        subscription_store=sub_store,
        subscriptions=subscriptions,
        authorizer=authorizer,
        trigger_runner=trigger_runner,
    )


async def compose_v4_dp9(
    *,
    v4_resources: V4ResourceServices,
    program_store: ProgramStore,
    dp7: V4Dp7Services,
    database: AsyncDatabase[dict[str, Any]] | None = None,
    state_store: AttemptStateStore | None = None,
    policy: AdmissionPolicy | None = None,
    policy_config: PolicyConfig | None = None,
    signing_key: bytes | None = None,
    gateway_url: str = "http://127.0.0.1:8000",
    tier2_verifier: ManifestVerifier | None = None,
    workflow_credential_issuers: Mapping[str, WorkflowCredentialIssuerPort] | None = None,
) -> V4Dp9Services:
    """Assemble DP9 AdmissionPolicy, TieredPluginLoader, AttemptGateway & durable AttemptState."""
    active_policy = policy or AdmissionPolicy(
        v4_resources.catalog,
        config=policy_config or PolicyConfig(extra_presets=default_policy_presets()),
    )
    plugin_loader = TieredPluginLoader(
        v4_resources.catalog,
        active_policy,
        tier2_verifier=tier2_verifier,
    )
    resolved_state: AttemptStateStore
    if state_store is not None:
        resolved_state = state_store
    elif database is not None:
        mongo_state = MongoAttemptStateStore(database)
        await mongo_state.initialize()
        resolved_state = mongo_state
    else:
        resolved_state = InMemoryAttemptStateStore()

    signer = AttemptTokenSigner(signing_key or AttemptTokenSigner.generate_key())
    egress_proxy = EgressAuthProxy(
        credential_broker=dp7.credential_broker,
        http_pool=v4_resources.http_pool,
        resource_store=v4_resources.store,
    )
    gateway = AttemptGateway(
        signer=signer,
        catalog=v4_resources.catalog,
        admission_store=dp7.admission_store,
        program_store=program_store,
        resource_store=v4_resources.store,
        policy=active_policy,
        state_store=resolved_state,
        cipher=v4_resources.cipher,
        credential_broker=dp7.credential_broker,
        budget_ledger=dp7.budget_ledger,
        egress_proxy=egress_proxy,
        workflow_credential_issuers=workflow_credential_issuers,
        gateway_url=gateway_url,
    )
    return V4Dp9Services(
        policy=active_policy,
        plugin_loader=plugin_loader,
        signer=signer,
        state_store=resolved_state,
        egress_proxy=egress_proxy,
        attempt_gateway=gateway,
    )
