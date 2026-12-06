"""Composition helpers for v4 Catalog, ResourceStore, HttpxClientPool, and ResourceProbeService."""

from collections.abc import AsyncIterator, Iterable, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass
from importlib import import_module
from typing import Any

import httpx
from pymongo.asynchronous.database import AsyncDatabase
from redis.asyncio import Redis

from lumora.admissions import (
    AdmissionStore,
    AdmitExecution,
    AdmittedExecutionRunner,
    InMemoryAdmissionStore,
)
from lumora.admissions.adapters.mongo_store import MongoAdmissionStore
from lumora.bootstrap.settings.plugins import DEFAULT_PLUGINS
from lumora.budgets import BudgetLedger, InMemoryBudgetLedger
from lumora.budgets.adapters.mongo_ledger import MongoBudgetLedger
from lumora.catalog import Catalog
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
from lumora.operations import OperationInvoker
from lumora.programs import CORE_PROGRAMS_PLUGIN
from lumora.programs.store import ProgramStore
from lumora.resources.adapters.http_pool import DestinationPolicy, HttpxClientPool
from lumora.resources.adapters.mongo_store import MongoResourceStore
from lumora.resources.adapters.secret_cipher import FernetSecretCipher
from lumora.resources.adapters.ssh_transport import SubprocessSshTransport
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
    admissions: AdmitExecution
    execution_runner: AdmittedExecutionRunner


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
        library = ResourceLibraryService(catalog, store, cipher=cipher)
        probe = ResourceProbeService(catalog, store, cipher=cipher)
        yield V4ResourceServices(
            catalog=catalog,
            store=store,
            cipher=cipher,
            library=library,
            probe=probe,
            http_pool=http_pool,
            host_ports=host_ports,
        )


async def compose_v4_dp7(
    *,
    v4_resources: V4ResourceServices,
    program_store: ProgramStore,
    database: AsyncDatabase[dict[str, Any]] | None = None,
    redis: Redis | None = None,
    token_client: OAuthTokenClient | None = None,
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
    )
    execution_runner = AdmittedExecutionRunner(
        admissions=admissions,
        catalog=v4_resources.catalog,
        program_store=program_store,
        resource_store=v4_resources.store,
        invoker=OperationInvoker(v4_resources.catalog, v4_resources.store),
        budget_ledger=budget_ledger,
        work_budgets=work_budgets,
    )
    return V4Dp7Services(
        oauth_apps=oauth_apps,
        connections=connections,
        credential_broker=broker,
        budget_ledger=budget_ledger,
        admissions=admissions,
        execution_runner=execution_runner,
    )
