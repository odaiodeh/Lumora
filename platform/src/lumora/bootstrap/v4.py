"""Composition helpers for v4 Catalog, ResourceStore, HttpxClientPool, and ResourceProbeService."""

from collections.abc import AsyncIterator, Iterable, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass
from importlib import import_module
from typing import Any

import httpx
from pymongo.asynchronous.database import AsyncDatabase

from lumora.bootstrap.settings.plugins import DEFAULT_V4_PLUGINS
from lumora.catalog import Catalog
from lumora.resources.adapters.http_pool import DestinationPolicy, HttpxClientPool
from lumora.resources.adapters.mongo_store import MongoResourceStore
from lumora.resources.adapters.secret_cipher import FernetSecretCipher
from lumora.resources.adapters.ssh_transport import SubprocessSshTransport
from lumora.resources.library import ResourceLibraryService
from lumora.resources.probe import ResourceProbeService
from lumora.resources.records import InMemoryResourceStore, ResourceStore
from lumora.sdk import HttpClientPool, Plugin, SshTransport, get_host_port_metadata


@dataclass(frozen=True)
class V4ResourceServices:
    """Composed v4 Catalog, Resource library, probe service, and worker-lifetime host ports."""

    catalog: Catalog
    store: ResourceStore
    library: ResourceLibraryService
    probe: ResourceProbeService
    http_pool: HttpxClientPool
    host_ports: Mapping[str, object]


def build_v4_catalog(modules: Iterable[str] = DEFAULT_V4_PLUGINS) -> Catalog:
    """Load and validate all installed Tier-1 v4 Plugin manifests."""
    catalog = Catalog()
    for module_name in dict.fromkeys(modules):
        module = import_module(module_name)
        plugin = getattr(module, "V4_PLUGIN", None)
        if not isinstance(plugin, Plugin):
            raise ValueError(f"v4 plugin module {module_name!r} does not export V4_PLUGIN")
        catalog.register_plugin(plugin)
    catalog.validate()
    return catalog


@asynccontextmanager
async def compose_v4_resources(
    *,
    database: AsyncDatabase[dict[str, Any]] | None = None,
    encryption_key: str | None = None,
    plugin_modules: Iterable[str] = DEFAULT_V4_PLUGINS,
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
        }
        library = ResourceLibraryService(catalog, store, cipher=cipher)
        probe = ResourceProbeService(catalog, store, cipher=cipher)
        yield V4ResourceServices(
            catalog=catalog,
            store=store,
            library=library,
            probe=probe,
            http_pool=http_pool,
            host_ports=host_ports,
        )
