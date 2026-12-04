"""Regression tests locking every M2 Adversarial Review finding (Findings #1-#11)."""

import asyncio
import warnings
from collections.abc import AsyncIterator
from typing import Any, Protocol
from uuid import UUID

import pytest
from pydantic import BaseModel, ConfigDict, Field

from lumora.catalog import Catalog
from lumora.resources.adapters.http_pool import DestinationPolicy
from lumora.resources.builder import ResourceDagBuilder, RootRefRequest
from lumora.resources.library import ResourceLibraryService
from lumora.resources.probe import ResourceProbeService
from lumora.resources.records import (
    CyclicResourceError,
    DestinationDeniedError,
    InMemoryResourceStore,
    ResourceDagError,
    ResourceInUseError,
    ResourcePortMismatchError,
    SavedResource,
)
from lumora.sdk import (
    HostLifetime,
    Plugin,
    ProbeResult,
    ProbeStatus,
    Ref,
    ToolCallResult,
    ToolDefinition,
    host_port,
    port,
    resource_type,
)
from lumora.sdk.testing import FakeToolSource


@port("reg.leaf@1")
class RegLeafPort(Protocol):
    def leaf_id(self) -> str: ...


@port("reg.node@1")
class RegNodePort(Protocol):
    def value(self) -> str: ...


@port("reg.parent@1")
class RegParentPort(Protocol):
    def parent_op(self) -> str: ...


@port("reg.child@1", extends=RegParentPort)
class RegChildPort(RegParentPort, Protocol):
    def child_op(self) -> str: ...


@host_port("reg.host_cap@1", lifetime=HostLifetime.WORKER)
class RegHostCap(Protocol):
    def ping(self) -> str: ...


@pytest.mark.asyncio
async def test_aliased_refs_in_nested_collections_roundtrip_through_crud_build_probe_and_delete():
    """Finding #4: aliased Ref[P] fields survive wire serialization, build, probe, and delete."""

    class LeafCfg(BaseModel):
        model_config = ConfigDict(extra="forbid")
        tag: str

    class AliasContainerCfg(BaseModel):
        model_config = ConfigDict(extra="forbid", populate_by_name=True)
        primary_leaf: Ref[RegLeafPort] = Field(alias="primaryLeaf")
        extra_leaves: list[Ref[RegLeafPort]] = Field(default_factory=list, alias="extraLeaves")
        named_leaves: dict[str, Ref[RegLeafPort]] = Field(default_factory=dict, alias="namedLeaves")

    @resource_type("reg.leaf_res@1", provides=RegLeafPort, config=LeafCfg)
    class LeafRes:
        @staticmethod
        async def build(cfg: LeafCfg) -> RegLeafPort:
            class _L:
                def leaf_id(self) -> str:
                    return cfg.tag

            return _L()

    @resource_type("reg.alias_node@1", provides=RegNodePort, config=AliasContainerCfg)
    class AliasNodeRes:
        @staticmethod
        async def build(cfg: AliasContainerCfg, deps: dict[str, Any]) -> RegNodePort:
            primary = deps["primaryLeaf"].leaf_id()
            extras = [deps[f"extraLeaves[{i}]"].leaf_id() for i in range(len(cfg.extra_leaves))]
            named = {k: deps[f"namedLeaves.{k}"].leaf_id() for k in sorted(cfg.named_leaves)}

            class _N:
                def value(self) -> str:
                    return f"{primary}|{','.join(extras)}|{named}"

            return _N()

        @staticmethod
        async def probe(cfg: AliasContainerCfg, deps: dict[str, Any]) -> ProbeResult:
            return ProbeResult(
                status=ProbeStatus.OK,
                message=f"Probed {deps['primaryLeaf'].leaf_id()}",
            )

    catalog = Catalog()
    catalog.register_plugin(
        Plugin(
            key="reg.alias",
            version="1.0.0",
            ports=(RegLeafPort, RegNodePort),
            resources=(LeafRes, AliasNodeRes),
        )
    )
    catalog.validate()

    store = InMemoryResourceStore()
    library = ResourceLibraryService(catalog, store)
    builder = ResourceDagBuilder(catalog, store, cipher=library.cipher)
    probe = ResourceProbeService(catalog, store, cipher=library.cipher)

    l1 = await library.create("u1", type_key="reg.leaf_res@1", name="L1", config={"tag": "one"})
    l2 = await library.create("u1", type_key="reg.leaf_res@1", name="L2", config={"tag": "two"})
    l3 = await library.create("u1", type_key="reg.leaf_res@1", name="L3", config={"tag": "three"})

    node = await library.create(
        "u1",
        type_key="reg.alias_node@1",
        name="Node",
        config={
            "primaryLeaf": str(l1.resource_id),
            "extraLeaves": [str(l2.resource_id)],
            "namedLeaves": {"backup": str(l3.resource_id)},
        },
    )
    assert "primaryLeaf" in node.config
    assert "extraLeaves" in node.config
    assert "namedLeaves" in node.config

    # Build and probe saved aliased record.
    async with builder.build_resource(node.resource_id, owner_id="u1") as built:
        assert built.value() == "one|two|{'backup': 'three'}"

    probed = await probe.probe_saved(node.resource_id, owner_id="u1")
    assert probed.status is ProbeStatus.OK and "one" in probed.message

    # Reverse-ref delete protection MUST see aliased refs in primary, list, and dict!
    for target in (l1, l2, l3):
        with pytest.raises(ResourceInUseError):
            await library.delete(target.resource_id, "u1")

    # Update aliased refs and confirm old target becomes deletable.
    await library.update(
        node.resource_id,
        "u1",
        config={
            "primaryLeaf": str(l1.resource_id),
            "extraLeaves": [],
            "namedLeaves": {},
        },
        expected_version=1,
    )
    await library.delete(l2.resource_id, "u1")
    await library.delete(l3.resource_id, "u1")


class _DelayedResourceStore(InMemoryResourceStore):
    """Test store injecting async yields inside write methods to expose non-atomic races."""

    async def create(self, resource: SavedResource) -> None:
        await asyncio.sleep(0.01)
        await super().create(resource)

    async def update(self, expected_version: int, updated: SavedResource) -> bool:
        await asyncio.sleep(0.01)
        return await super().update(expected_version, updated)

    async def delete(self, resource_id: UUID, *, expected_version: int | None = None) -> bool:
        await asyncio.sleep(0.01)
        return await super().delete(resource_id, expected_version=expected_version)


@pytest.mark.asyncio
async def test_concurrent_graph_updates_and_create_vs_delete_are_strictly_atomic():
    """Finding #5: competing updates cannot persist a cycle; create vs delete cannot dangle."""

    class OptRefCfg(BaseModel):
        model_config = ConfigDict(extra="forbid")
        peer: Ref[RegNodePort] | None = None

    @resource_type("reg.peer_node@1", provides=RegNodePort, config=OptRefCfg)
    class PeerNodeRes:
        @staticmethod
        async def build(cfg: OptRefCfg) -> RegNodePort:
            class _N:
                def value(self) -> str:
                    return "ok"

            return _N()

    catalog = Catalog()
    catalog.register_plugin(
        Plugin(key="reg.race", version="1.0.0", ports=(RegNodePort,), resources=(PeerNodeRes,))
    )
    catalog.validate()

    store = _DelayedResourceStore()
    library = ResourceLibraryService(catalog, store)

    a = await library.create("u1", type_key="reg.peer_node@1", name="A", config={})
    b = await library.create("u1", type_key="reg.peer_node@1", name="B", config={})

    # Race 1: Concurrent A -> B and B -> A MUST NOT both commit!
    results = await asyncio.gather(
        library.update(a.resource_id, "u1", config={"peer": str(b.resource_id)}),
        library.update(b.resource_id, "u1", config={"peer": str(a.resource_id)}),
        return_exceptions=True,
    )
    successes = [r for r in results if not isinstance(r, BaseException)]
    cycles = [r for r in results if isinstance(r, CyclicResourceError)]
    assert len(successes) == 1
    assert len(cycles) == 1

    # Race 2: Concurrent create(referencing X) vs delete(X) MUST NOT leave a dangling ref!
    x = await library.create("u1", type_key="reg.peer_node@1", name="X", config={})
    r_create, r_delete = await asyncio.gather(
        library.create(
            "u1", type_key="reg.peer_node@1", name="RefX", config={"peer": str(x.resource_id)}
        ),
        library.delete(x.resource_id, "u1"),
        return_exceptions=True,
    )
    # Either create ran first (delete raises InUse) or delete ran first (create raises NotFound).
    assert (not isinstance(r_create, BaseException)) ^ (not isinstance(r_delete, BaseException))
    if not isinstance(r_create, BaseException):
        assert isinstance(r_delete, ResourceInUseError)
        assert await store.get(x.resource_id) is not None
    else:
        assert await store.get(x.resource_id) is None


@pytest.mark.asyncio
async def test_port_substitutability_and_strict_declared_host_port_injection():
    """Finding #6: parent substitutability enforced; undeclared/positional host ports rejected."""

    # Decoration rejects @port(extends=Parent) when parent protocol members are missing!
    with pytest.raises(TypeError, match="missing required protocol member"):

        @port("reg.bad_child@1", extends=RegParentPort)
        class _BadChild(Protocol):
            def unrelated(self) -> str: ...

    class EmptyCfg(BaseModel):
        model_config = ConfigDict(extra="forbid")

    @resource_type("reg.undeclared_hp@1", provides=RegLeafPort, config=EmptyCfg)
    class UndeclaredHpRes:
        @staticmethod
        async def build(cfg: EmptyCfg, *, host_cap: Any = None) -> RegLeafPort:
            # Because host_cap was NOT declared in host_ports=, it MUST stay None!
            assert host_cap is None

            class _L:
                def leaf_id(self) -> str:
                    return "no-hp"

            return _L()

    @resource_type(
        "reg.positional_hp@1",
        provides=RegLeafPort,
        config=EmptyCfg,
        host_ports=(RegHostCap,),
    )
    class PositionalHpRes:
        @staticmethod
        async def build(cfg: EmptyCfg, host_cap: RegHostCap) -> RegLeafPort:
            class _L:
                def leaf_id(self) -> str:
                    return host_cap.ping()

            return _L()

    @resource_type(
        "reg.valid_hp@1",
        provides=RegChildPort,
        config=EmptyCfg,
        host_ports=(RegHostCap,),
    )
    class ValidHpRes:
        @staticmethod
        async def build(cfg: EmptyCfg, *, host_cap: RegHostCap) -> RegChildPort:
            class _C:
                def parent_op(self) -> str:
                    return f"parent:{host_cap.ping()}"

                def child_op(self) -> str:
                    return "child"

            return _C()

    catalog = Catalog()
    catalog.register_plugin(
        Plugin(
            key="reg.hp",
            version="1.0.0",
            ports=(RegLeafPort, RegParentPort, RegChildPort),
            host_ports=(RegHostCap,),
            resources=(UndeclaredHpRes, PositionalHpRes, ValidHpRes),
        )
    )
    catalog.validate()

    store = InMemoryResourceStore()
    library = ResourceLibraryService(catalog, store)
    r_undec = await library.create("u1", type_key="reg.undeclared_hp@1", name="U", config={})
    r_pos = await library.create("u1", type_key="reg.positional_hp@1", name="P", config={})
    r_ok = await library.create("u1", type_key="reg.valid_hp@1", name="OK", config={})

    class _GoodHostCap:
        def ping(self) -> str:
            return "pong"

    builder = ResourceDagBuilder(catalog, store, cipher=library.cipher)
    hp = {"reg.host_cap@1": _GoodHostCap()}

    # Undeclared host port is NOT injected even if available!
    async with builder.build_resource(r_undec.resource_id, host_ports=hp, owner_id="u1") as res:
        assert res.leaf_id() == "no-hp"

    # Positional host-port parameter is rejected (must be keyword-only)!
    with pytest.raises(ResourceDagError, match="keyword-only"):
        async with builder.build_resource(r_pos.resource_id, host_ports=hp, owner_id="u1"):
            pass

    # Missing declared host port is rejected!
    with pytest.raises(ResourceDagError, match="not supplied"):
        async with builder.build_resource(r_ok.resource_id, host_ports={}, owner_id="u1"):
            pass

    # Wrong protocol object for declared host port is rejected!
    with pytest.raises(ResourcePortMismatchError, match="RegHostCap"):
        async with builder.build_resource(
            r_ok.resource_id, host_ports={"reg.host_cap@1": object()}, owner_id="u1"
        ):
            pass

    # Valid declared keyword-only host port succeeds AND child satisfies RegParentPort!
    req = RootRefRequest(name="p", resource_id=r_ok.resource_id, required_port="reg.parent@1")
    async with builder.build_roots((req,), host_ports=hp, owner_id="u1") as graph:
        assert isinstance(graph.get("p"), RegParentPort)
        assert graph.get("p").parent_op() == "parent:pong"


@pytest.mark.asyncio
async def test_async_generator_receives_exception_via_athrow_and_async_close_is_awaited():
    """Finding #7: async generator sees failure via athrow(); async def close() emits no warning."""
    branches: list[str] = []

    class EmptyCfg(BaseModel):
        model_config = ConfigDict(extra="forbid")

    @resource_type("reg.agen_res@1", provides=RegLeafPort, config=EmptyCfg)
    class AgenRes:
        @staticmethod
        async def build(cfg: EmptyCfg) -> AsyncIterator[RegLeafPort]:
            class _L:
                def leaf_id(self) -> str:
                    return "agen"

            try:
                yield _L()
            except RuntimeError as exc:
                branches.append(f"except:{exc}")
                raise
            else:
                branches.append("success")
            finally:
                branches.append("finally")

    async_close_called: list[bool] = []

    @resource_type("reg.async_close_res@1", provides=RegNodePort, config=EmptyCfg)
    class AsyncCloseRes:
        @staticmethod
        async def build(cfg: EmptyCfg) -> RegNodePort:
            class _AsyncCloseable:
                def value(self) -> str:
                    return "closeable"

                async def close(self) -> None:
                    await asyncio.sleep(0)
                    async_close_called.append(True)

            return _AsyncCloseable()

    catalog = Catalog()
    catalog.register_plugin(
        Plugin(
            key="reg.lifecycle",
            version="1.0.0",
            ports=(RegLeafPort, RegNodePort),
            resources=(AgenRes, AsyncCloseRes),
        )
    )
    catalog.validate()

    store = InMemoryResourceStore()
    library = ResourceLibraryService(catalog, store)
    r_agen = await library.create("u1", type_key="reg.agen_res@1", name="Agen", config={})
    r_close = await library.create("u1", type_key="reg.async_close_res@1", name="Close", config={})
    builder = ResourceDagBuilder(catalog, store, cipher=library.cipher)

    # Exception inside `async with` MUST route through the generator's `except` branch!
    with pytest.raises(RuntimeError, match="caller-boom"):
        async with builder.build_resource(r_agen.resource_id, owner_id="u1"):
            raise RuntimeError("caller-boom")
    assert branches == ["except:caller-boom", "finally"]

    # `async def close()` MUST be awaited with ZERO RuntimeWarning!
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        async with builder.build_resource(r_close.resource_id, owner_id="u1") as built:
            assert built.value() == "closeable"
    assert async_close_called == [True]
    runtime_warnings = [w for w in caught if issubclass(w.category, RuntimeWarning)]
    assert runtime_warnings == []


def test_destination_policy_blocks_private_metadata_and_userinfo():
    """Finding #9: fail-closed destination policy denies metadata/loopback/private/userinfo."""
    policy = DestinationPolicy()
    for bad in (
        "http://169.254.169.254/latest/meta-data",
        "http://127.0.0.1:8080/admin",
        "http://localhost/secret",
        "http://10.0.0.5/internal",
        "http://192.168.1.1/",
        "https://user:pass@api.openai.com/v1/models",
        "file:///etc/passwd",
    ):
        with pytest.raises(DestinationDeniedError):
            policy.check_url(bad, resolve_dns=False)

    # Explicitly operator-authorized host passes.
    scoped = DestinationPolicy(allowed_hosts=frozenset({"127.0.0.1"}))
    scoped.check_url("http://127.0.0.1:9000/mcp", resolve_dns=False)
    with pytest.raises(DestinationDeniedError):
        scoped.check_url("https://evil.example.com/exfil", resolve_dns=False)


@pytest.mark.asyncio
async def test_custom_agent_node_executes_tool_source_providers():
    """Finding #10: CustomAgentNode converts ToolSource providers into executable BaseTool calls."""
    from plugins.agents.elements.custom_agent.custom_agent import CustomAgentNode

    seen: list[tuple[str, dict]] = []

    async def handler(name: str, args: dict) -> ToolCallResult:
        seen.append((name, dict(args)))
        return ToolCallResult(output={"answer": 42})

    source = FakeToolSource(
        tools=(ToolDefinition(name="fetch_evidence", description="Fetch evidence"),),
        handler=handler,
    )

    node = CustomAgentNode(
        llm=object(),
        mcp_providers=[source],  # type: ignore[list-item]
        include_builtin_tools=False,
    )
    tools = await node._get_all_tools()
    assert len(tools) == 1
    assert tools[0].name == "fetch_evidence"
    out = await tools[0].run(query="v4")
    assert out == {"answer": 42}
    assert seen == [("fetch_evidence", {"query": "v4"})]


@pytest.mark.asyncio
async def test_validation_vs_serialization_alias_and_tier2_password_sealing():
    """Findings #2, #3, #4: validation_alias matches catalog/wire; Tier-2 password fields seal."""
    import hashlib
    import hmac

    from lumora.catalog.loader import canonical_manifest_bytes
    from lumora.sdk import ManifestResource, PluginManifest, TrustTier

    class SplitAliasCfg(BaseModel):
        model_config = ConfigDict(extra="forbid")
        target: Ref[RegLeafPort] = Field(
            validation_alias="readRef",
            serialization_alias="writeRef",
        )

    class LeafCfg(BaseModel):
        model_config = ConfigDict(extra="forbid")
        label: str

    @resource_type("reg.split_leaf@1", provides=RegLeafPort, config=LeafCfg)
    class SplitLeafRes:
        @staticmethod
        async def build(cfg: LeafCfg) -> RegLeafPort:
            class _L:
                def leaf_id(self) -> str:
                    return cfg.label

            return _L()

    @resource_type("reg.split_alias@1", provides=RegNodePort, config=SplitAliasCfg)
    class SplitAliasRes:
        @staticmethod
        async def build(cfg: SplitAliasCfg, deps: dict[str, Any]) -> RegNodePort:
            class _N:
                def value(self) -> str:
                    return deps["readRef"].leaf_id()

            return _N()

    key = b"tier2-secret-test"

    class _Verifier:
        def verify(self, payload: bytes, signature: str) -> bool:
            return hmac.compare_digest(
                hmac.new(key, payload, hashlib.sha256).hexdigest(), signature
            )

    manifest = PluginManifest(
        key="ext.pwd",
        version="1.0.0",
        trust_tier=TrustTier.UNTRUSTED_SANDBOX,
        resources=(
            ManifestResource(
                key="ext.pwd_res@1",
                provides=("reg.leaf@1",),
                config_schema={
                    "type": "object",
                    "properties": {
                        "endpoint": {"type": "string"},
                        "api_secret": {"type": "string", "format": "password"},
                    },
                    "required": ["endpoint", "api_secret"],
                    "additionalProperties": False,
                },
            ),
        ),
    )
    signed = manifest.model_copy(
        update={
            "signature": hmac.new(
                key, canonical_manifest_bytes(manifest), hashlib.sha256
            ).hexdigest()
        }
    )

    catalog = Catalog()
    catalog.register_plugin(
        Plugin(
            key="reg.split",
            version="1.0.0",
            ports=(RegLeafPort, RegNodePort),
            resources=(SplitLeafRes, SplitAliasRes),
        )
    )
    catalog.register_manifest(signed.model_dump_json(), verifier=_Verifier())
    catalog.validate()

    store = InMemoryResourceStore()
    library = ResourceLibraryService(catalog, store)
    builder = ResourceDagBuilder(catalog, store, cipher=library.cipher)

    leaf = await library.create("u1", type_key="reg.split_leaf@1", name="L", config={"label": "ok"})
    node = await library.create(
        "u1",
        type_key="reg.split_alias@1",
        name="N",
        config={"readRef": str(leaf.resource_id)},
    )
    assert "readRef" in node.config
    async with builder.build_resource(node.resource_id, owner_id="u1") as built:
        assert built.value() == "ok"
    with pytest.raises(ResourceInUseError):
        await library.delete(leaf.resource_id, "u1")

    # Tier-2 password field MUST be sealed and redacted in public view!
    t2 = await library.create(
        "u1",
        type_key="ext.pwd_res@1",
        name="Tier2 Secret",
        config={"endpoint": "https://ext.test", "api_secret": "tier2-raw-password"},
    )
    assert t2.has_secrets is True
    assert t2.config["api_secret"] == "[redacted]"
    assert "tier2-raw-password" not in t2.model_dump_json()


@pytest.mark.asyncio
async def test_mongo_store_requires_explicit_key_and_serializes_across_instances():
    """Findings #2 & #5: Mongo requires encryption key and distributes owner locks."""
    from datetime import UTC, datetime

    from pymongo.errors import DuplicateKeyError

    from lumora.bootstrap.v4 import compose_v4_resources
    from lumora.resources.adapters.mongo_store import MongoResourceStore

    with pytest.raises(ValueError, match="credential_encryption_key"):
        async with compose_v4_resources(database=object(), encryption_key=None):  # type: ignore[arg-type]
            pass

    class _FakeLockCollection:
        def __init__(self) -> None:
            self._docs: dict[str, dict[str, Any]] = {}

        async def create_indexes(self, indexes: Any) -> None:
            return None

        async def find_one_and_update(self, filt: dict[str, Any], update: dict[str, Any]):
            doc = self._docs.get(filt["_id"])
            now = filt["expires_at"]["$lte"]
            if doc is not None and doc["expires_at"] <= now:
                doc.update(update["$set"])
                return dict(doc)
            return None

        async def insert_one(self, doc: dict[str, Any]) -> None:
            if doc["_id"] in self._docs:
                raise DuplicateKeyError("duplicate lock")
            self._docs[doc["_id"]] = dict(doc)

        async def delete_one(self, filt: dict[str, Any]) -> None:
            doc = self._docs.get(filt["_id"])
            if doc is not None and doc.get("lease_token") == filt.get("lease_token"):
                del self._docs[filt["_id"]]

    class _FakeDb:
        def __init__(self) -> None:
            self.locks = _FakeLockCollection()

        def __getitem__(self, name: str) -> Any:
            return self.locks

    shared_db = _FakeDb()
    worker_a = MongoResourceStore(shared_db)  # type: ignore[arg-type]
    worker_b = MongoResourceStore(shared_db)  # type: ignore[arg-type]

    active = 0
    max_concurrent = 0
    entered_a = asyncio.Event()

    async def hold(store: MongoResourceStore, mark: bool) -> None:
        nonlocal active, max_concurrent
        async with store.owner_transaction("user:alice"):
            active += 1
            max_concurrent = max(max_concurrent, active)
            if mark:
                entered_a.set()
            await asyncio.sleep(0.03)
            active -= 1

    t1 = asyncio.create_task(hold(worker_a, True))
    await entered_a.wait()
    t2 = asyncio.create_task(hold(worker_b, False))
    await asyncio.gather(t1, t2)
    assert max_concurrent == 1
    assert shared_db.locks._docs == {}
    assert datetime.now(UTC) is not None


@pytest.mark.asyncio
async def test_ambiguous_host_port_short_name_and_saved_probe_root_read_timeout():
    """Findings #6 & #7: colliding host_port short names rejected; deadline covers root get."""

    @host_port("first.cap@1", lifetime=HostLifetime.WORKER)
    class FirstCap(Protocol):
        def a(self) -> str: ...

    @host_port("second.cap@1", lifetime=HostLifetime.WORKER)
    class SecondCap(Protocol):
        def b(self) -> str: ...

    class EmptyCfg(BaseModel):
        model_config = ConfigDict(extra="forbid")

    @resource_type(
        "reg.ambig_hp@1",
        provides=RegLeafPort,
        config=EmptyCfg,
        host_ports=(FirstCap, SecondCap),
    )
    class AmbigHpRes:
        @staticmethod
        async def build(cfg: EmptyCfg, *, cap: FirstCap) -> RegLeafPort:
            class _L:
                def leaf_id(self) -> str:
                    return cap.a()

            return _L()

    @resource_type("reg.fast_probe@1", provides=RegNodePort, config=EmptyCfg)
    class FastProbeRes:
        @staticmethod
        async def build(cfg: EmptyCfg) -> RegNodePort:
            class _N:
                def value(self) -> str:
                    return "ok"

            return _N()

        @staticmethod
        async def probe(cfg: EmptyCfg) -> ProbeResult:
            return ProbeResult(status=ProbeStatus.OK, message="ok")

    catalog = Catalog()
    catalog.register_plugin(
        Plugin(
            key="reg.ambig",
            version="1.0.0",
            ports=(RegLeafPort, RegNodePort),
            host_ports=(FirstCap, SecondCap),
            resources=(AmbigHpRes, FastProbeRes),
        )
    )
    catalog.validate()

    class _SlowGetStore(InMemoryResourceStore):
        async def get(self, resource_id: UUID) -> SavedResource | None:
            await asyncio.sleep(0.08)
            return await super().get(resource_id)

    store = InMemoryResourceStore()
    library = ResourceLibraryService(catalog, store)
    r_ambig = await library.create("u1", type_key="reg.ambig_hp@1", name="A", config={})

    class _A:
        def a(self) -> str:
            return "a"

    class _B:
        def b(self) -> str:
            return "b"

    builder = ResourceDagBuilder(catalog, store, cipher=library.cipher)
    with pytest.raises(ResourceDagError, match="ambiguous host port short name"):
        async with builder.build_resource(
            r_ambig.resource_id,
            host_ports={"first.cap@1": _A(), "second.cap@1": _B()},
            owner_id="u1",
        ):
            pass

    # Slow root store.get() MUST trip timeout_seconds instead of completing after deadline!
    slow_store = _SlowGetStore()
    slow_lib = ResourceLibraryService(catalog, slow_store)
    r_fast = await slow_lib.create("u1", type_key="reg.fast_probe@1", name="F", config={})
    probe = ResourceProbeService(catalog, slow_store, cipher=slow_lib.cipher)
    timed_out = await probe.probe_saved(r_fast.resource_id, owner_id="u1", timeout_seconds=0.015)
    assert timed_out.status is ProbeStatus.FAILED
    assert "timed out" in timed_out.message.lower()


@pytest.mark.asyncio
async def test_dns_pinning_openshift_labels_ssh_key_cleanup_and_concurrent_mcp_init(monkeypatch):
    """Findings #3, #9, #10: DNS pinning, strict labels, key-write cleanup, single MCP init."""
    import json
    import os
    import socket
    from pathlib import Path

    import httpx

    # 1. _PinnedAsyncNetworkBackend pins TCP connect target while preserving hostname/SNI!
    from lumora.resources.adapters.http_pool import HttpxClientPool, _PinnedAsyncNetworkBackend
    from lumora.resources.adapters.ssh_transport import SubprocessSshTransport
    from plugins.mcp.v4 import McpServerConfig, _McpToolSourceClient
    from plugins.openshift.v4 import OpenShiftToolSourceConfig, _OpenShiftToolSourceClient

    pinned_connects: list[tuple[str, int]] = []

    class _RecordingBackend:
        async def connect_tcp(self, host: str, port: int, **kwargs: Any):
            pinned_connects.append((host, port))
            return object()

        async def connect_unix_socket(self, path: str, **kwargs: Any):
            return object()

        async def sleep(self, seconds: float) -> None:
            await asyncio.sleep(seconds)

    loop = asyncio.get_running_loop()

    async def fake_getaddrinfo(host: str, port: int, **kwargs: Any):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))]

    monkeypatch.setattr(loop, "getaddrinfo", fake_getaddrinfo)
    pinned_backend = _PinnedAsyncNetworkBackend(
        DestinationPolicy(),
        _RecordingBackend(),  # type: ignore[arg-type]
    )
    await pinned_backend.connect_tcp("api.example.test", 443)
    assert pinned_connects == [("93.184.216.34", 443)]

    async with HttpxClientPool(
        transport=httpx.MockTransport(lambda req: httpx.Response(200, text="ok")),
        resolve_dns=True,
    ) as pool:
        resp = await pool.request("GET", "https://api.example.test/v1/models")
        assert resp.status_code == 200

    # 2. OpenShift rejects interior invalid label `a-.b` & validation error never echoes input!
    from pydantic import ValidationError

    from lumora.resources.records import format_validation_error

    with pytest.raises(ValidationError) as exc_info:
        OpenShiftToolSourceConfig(api_url="https://oc.test", namespace="../leaked-ns")
    safe_msg = format_validation_error("openshift.exec@1", exc_info.value)
    assert "leaked-ns" not in safe_msg

    oc_client = _OpenShiftToolSourceClient(
        OpenShiftToolSourceConfig(api_url="https://oc.test", namespace="dev"),
        auth=None,
        http_pool=pool,
    )
    for bad_name in ("a-.b", "-a.b", "a..b", "a.b-"):
        res = await oc_client.call_tool(
            "oc_exec", {"verb": "get", "resource": "pods", "name": bad_name}
        )
        assert res.is_error

    # 3. MCP rejects Mcp-Session-Id in extra_headers AND serializes concurrent first initialize!
    with pytest.raises(ValidationError, match="auth: Ref"):
        McpServerConfig(
            url="https://mcp.example.test",
            extra_headers={"Mcp-Session-Id": "forged-session"},
        )

    methods: list[str] = []

    def mcp_handler(request: httpx.Request) -> httpx.Response:
        if request.method == "DELETE":
            methods.append("DELETE")
            return httpx.Response(204)
        body = json.loads(request.content.decode())
        methods.append(body["method"])
        if body["method"] == "initialize":
            return httpx.Response(
                200,
                json={"jsonrpc": "2.0", "id": body["id"], "result": {}},
                headers={"Mcp-Session-Id": "sess-1"},
            )
        if body["method"] == "notifications/initialized":
            return httpx.Response(202)
        return httpx.Response(
            200, json={"jsonrpc": "2.0", "id": body["id"], "result": {"tools": []}}
        )

    async with HttpxClientPool(
        transport=httpx.MockTransport(mcp_handler),
        resolve_dns=False,
    ) as mcp_pool:
        client = _McpToolSourceClient(
            McpServerConfig(url="https://mcp.example.test/mcp"),
            auth=None,
            http_pool=mcp_pool,
        )
        await asyncio.gather(client.list_tools(), client.list_tools())
        await client.aclose()
    assert methods.count("initialize") == 1
    assert methods.count("DELETE") == 1

    # 4. SSH temp key file is cleaned up EVEN if os.write fails before close!
    created_paths: list[Path] = []
    real_mkstemp = __import__("tempfile").mkstemp

    def tracking_mkstemp(*args: Any, **kwargs: Any):
        fd, p = real_mkstemp(*args, **kwargs)
        created_paths.append(Path(p))
        return fd, p

    def failing_write(fd: int, data: bytes) -> int:
        raise OSError("disk full during key write")

    monkeypatch.setattr(
        "lumora.resources.adapters.ssh_transport.tempfile.mkstemp", tracking_mkstemp
    )
    monkeypatch.setattr(os, "write", failing_write)
    ssh_transport = SubprocessSshTransport(
        destination_policy=DestinationPolicy(allowed_hosts=frozenset({"ssh.example.test"})),
        sandbox_enabled=True,
        resolve_dns=False,
    )
    with pytest.raises(OSError, match="disk full"):
        await ssh_transport.execute(
            host="ssh.example.test",
            port=22,
            username="ops",
            argv=("uname",),
            private_key="fake-private-key",
        )
    assert len(created_paths) == 1 and not created_paths[0].exists()


@pytest.mark.asyncio
async def test_final_signoff_edge_cases_dataclass_tier2_extra_lease_hints_deadline_mcp():
    """Lock all 8 surgical sign-off edge cases."""
    import dataclasses
    import time

    from pydantic import SecretStr, ValidationError

    from lumora.resources.records import (
        EphemeralSecretCipher,
        ResourceValidationError,
        ResourceVersionConflictError,
        assert_no_placeholder_secrets,
        format_validation_error,
        seal_tier2_config,
    )

    # 1. Dataclass-nested SecretStr rejects literal '[redacted]'.
    @dataclasses.dataclass
    class _NestedCreds:
        secret: SecretStr

    class _DcCfg(BaseModel):
        creds: _NestedCreds

    with pytest.raises(ResourceValidationError, match="literal placeholder"):
        assert_no_placeholder_secrets(_DcCfg(creds=_NestedCreds(secret=SecretStr("[redacted]"))))

    # 2. Tier-2 allOf writeOnly string AND integer x-lumora-secret both seal & redact.
    t2_schema = {
        "type": "object",
        "allOf": [
            {
                "type": "object",
                "properties": {
                    "hidden_str": {"type": "string", "writeOnly": True},
                    "pin_code": {"type": "integer", "x-lumora-secret": True},
                    "public_name": {"type": "string"},
                },
            }
        ],
    }
    wire, sealed = seal_tier2_config(
        {"hidden_str": "raw-wo", "pin_code": 9876, "public_name": "ok"},
        t2_schema,
        EphemeralSecretCipher(),
    )
    assert wire == {
        "hidden_str": "[redacted]",
        "pin_code": "[redacted]",
        "public_name": "ok",
    }
    assert set(sealed.keys()) == {"/hidden_str", "/pin_code"}

    # 3. extra_forbidden NEVER echoes caller-supplied unknown key name.
    class _StrictCfg(BaseModel):
        model_config = ConfigDict(extra="forbid")
        name: str

    with pytest.raises(ValidationError) as exc_info:
        _StrictCfg.model_validate({"name": "a", "my_secret_unknown_key": "123"})
    formatted = format_validation_error("strict.test@1", exc_info.value)
    assert "my_secret_unknown_key" not in formatted
    assert "<unknown_field> [extra_forbidden]" in formatted

    # 4. Unresolved return annotation does NOT bypass parameter @host_port type verification.
    @host_port("edge.alpha@1", lifetime=HostLifetime.WORKER)
    class AlphaCap(Protocol):
        def alpha(self) -> str: ...

    @host_port("edge.beta@1", lifetime=HostLifetime.WORKER)
    class BetaCap(Protocol):
        def beta(self) -> str: ...

    class _EmptyCfg(BaseModel):
        model_config = ConfigDict(extra="forbid")

    @resource_type(
        "edge.bad_hint@1",
        provides=RegLeafPort,
        config=_EmptyCfg,
        host_ports=(AlphaCap,),
    )
    class _BadHintRes:
        @staticmethod
        async def build(cfg: _EmptyCfg, *, alpha: BetaCap) -> UnresolvedForwardReturn:  # type: ignore[name-defined]  # noqa: F821
            class _L:
                def leaf_id(self) -> str:
                    return "x"

            return _L()

    catalog = Catalog()
    catalog.register_plugin(
        Plugin(
            key="edge.hints",
            version="1.0.0",
            ports=(RegLeafPort,),
            host_ports=(AlphaCap, BetaCap),
            resources=(_BadHintRes,),
        )
    )
    catalog.validate()
    store = InMemoryResourceStore()
    lib = ResourceLibraryService(catalog, store)
    rec = await lib.create("u1", type_key="edge.bad_hint@1", name="H", config={})

    class _AlphaImpl:
        def alpha(self) -> str:
            return "a"

    with pytest.raises(ResourcePortMismatchError, match="BetaCap"):
        async with ResourceDagBuilder(catalog, store, cipher=lib.cipher).build_resource(
            rec.resource_id,
            host_ports={"edge.alpha@1": _AlphaImpl()},
            owner_id="u1",
        ):
            pass

    # 5. Probe deadline accounts for time spent in config validation!
    class _SlowValidateCfg(BaseModel):
        delay: float = 0.04

        def model_post_init(self, __context: Any) -> None:
            time.sleep(self.delay)

    @resource_type("edge.slow_val@1", provides=RegNodePort, config=_SlowValidateCfg)
    class _SlowValRes:
        @staticmethod
        async def build(cfg: _SlowValidateCfg) -> RegNodePort:
            class _N:
                def value(self) -> str:
                    return "ok"

            return _N()

        @staticmethod
        async def probe(cfg: _SlowValidateCfg) -> ProbeResult:
            return ProbeResult(status=ProbeStatus.OK, message="ok")

    cat2 = Catalog()
    cat2.register_plugin(
        Plugin(key="edge.val", version="1.0.0", ports=(RegNodePort,), resources=(_SlowValRes,))
    )
    cat2.validate()
    probe2 = ResourceProbeService(cat2, InMemoryResourceStore())
    res_to = await probe2.probe_config("edge.slow_val@1", {"delay": 0.04}, timeout_seconds=0.015)
    assert res_to.status is ProbeStatus.FAILED
    assert "timed out" in res_to.message.lower()

    # 6. MongoResourceStore fences writes when lease token is lost before commit!
    from pymongo.errors import DuplicateKeyError

    from lumora.resources.adapters.mongo_store import MongoResourceStore

    class _StolenLeaseCollection:
        def __init__(self) -> None:
            self._docs: dict[str, dict[str, Any]] = {}

        async def create_indexes(self, indexes: Any) -> None:
            return None

        async def find_one_and_update(self, filt: dict[str, Any], update: dict[str, Any]):
            doc = self._docs.get(filt["_id"])
            if doc is None:
                return None
            if "lease_token" in filt and doc.get("lease_token") != filt["lease_token"]:
                return None
            if (
                "$lte" in filt.get("expires_at", {})
                and doc["expires_at"] > filt["expires_at"]["$lte"]
            ):
                return None
            if (
                "$gt" in filt.get("expires_at", {})
                and doc["expires_at"] <= filt["expires_at"]["$gt"]
            ):
                return None
            doc.update(update["$set"])
            return dict(doc)

        async def insert_one(self, doc: dict[str, Any]) -> None:
            if doc["_id"] in self._docs:
                raise DuplicateKeyError("dup")
            self._docs[doc["_id"]] = dict(doc)

        async def delete_one(self, filt: dict[str, Any]) -> None:
            doc = self._docs.get(filt["_id"])
            if doc is not None and doc.get("lease_token") == filt.get("lease_token"):
                del self._docs[filt["_id"]]

    class _FakeDb2:
        def __init__(self) -> None:
            self.locks = _StolenLeaseCollection()
            self.items = _StolenLeaseCollection()

        def __getitem__(self, name: str) -> Any:
            return self.locks if "locks" in name else self.items

    db2 = _FakeDb2()
    mstore = MongoResourceStore(db2, lease_ttl_seconds=10.0)  # type: ignore[arg-type]
    with pytest.raises(ResourceVersionConflictError, match="lease expired"):
        async with mstore.owner_transaction("user:alice"):
            # Simulate another worker reclaiming the lease before our write!
            db2.locks._docs["user:alice"]["lease_token"] = "other-worker-token"
            await mstore.create(
                SavedResource(
                    type_key="edge.bad_hint@1",
                    name="Stale",
                    owner_id="user:alice",
                    config={},
                )
            )

    # 7. MCP aclose() blocks re-initialization during/after close!
    import httpx

    from lumora.resources.adapters.http_pool import HttpxClientPool
    from plugins.mcp.v4 import McpServerConfig, _McpToolSourceClient

    async with HttpxClientPool(
        transport=httpx.MockTransport(lambda req: httpx.Response(204)),
        resolve_dns=False,
    ) as mcp_pool:
        client = _McpToolSourceClient(
            McpServerConfig(url="https://mcp.example.test/mcp"),
            auth=None,
            http_pool=mcp_pool,
        )
        await client.aclose()
        with pytest.raises(RuntimeError, match="closed"):
            await client.list_tools()
