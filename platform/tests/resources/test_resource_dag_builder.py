"""Tests for M2 ResourceDagBuilder: diamond dedup, EDGE_ISOLATED, cycles, LIFO teardown."""

import asyncio
from typing import Annotated, Protocol
from uuid import uuid4

import httpx
import pytest
from pydantic import BaseModel

from lumora.catalog import Catalog, TrustTierViolationError
from lumora.resources.adapters.http_pool import HttpxClientPool
from lumora.resources.builder import ResourceDagBuilder, RootRefRequest
from lumora.resources.errors import (
    CyclicResourceError,
    ResourceAccessError,
    ResourcePortMismatchError,
)
from lumora.resources.store import (
    InMemoryResourceStore,
    SavedResource,
)
from lumora.sdk import (
    BearerAuth,
    HttpAuth,
    HttpClientPool,
    Plugin,
    Ref,
    Scope,
    port,
    resource_type,
)


@port("dag.leaf@1", group="test")
class LeafPort(Protocol):
    @property
    def instance_id(self) -> int: ...


@port("dag.branch@1", group="test")
class BranchPort(Protocol):
    @property
    def leaf(self) -> LeafPort: ...


@port("dag.root@1", group="test")
class RootPort(Protocol):
    @property
    def left(self) -> BranchPort: ...

    @property
    def right(self) -> BranchPort: ...


@port("dag.other@1", group="test")
class OtherPort(Protocol):
    def ping(self) -> str: ...


class _TrackedInstance:
    def __init__(self, label: str, instance_id: int, events: list[str], **attrs) -> None:
        self.label = label
        self.instance_id = instance_id
        self._events = events
        for k, v in attrs.items():
            setattr(self, k, v)
        self._events.append(f"build:{label}:{instance_id}")

    async def aclose(self) -> None:
        self._events.append(f"close:{self.label}:{self.instance_id}")


def _build_dag_catalog(
    events: list[str], *, fail_on: str | None = None, cancel_on: str | None = None
) -> Catalog:
    counter = {"n": 0}

    def next_id() -> int:
        counter["n"] += 1
        return counter["n"]

    class LeafCfg(BaseModel):
        name: str = "leaf"

    class BranchCfg(BaseModel):
        leaf: Ref[LeafPort]

    class IsolatedBranchCfg(BaseModel):
        leaf: Annotated[Ref[LeafPort], Scope.EDGE_ISOLATED]

    class RootCfg(BaseModel):
        left: Ref[BranchPort]
        right: Ref[BranchPort]

    class CyclicCfg(BaseModel):
        peer: Ref[LeafPort] | None = None

    @resource_type("dag.leaf_res@1", provides=LeafPort, config=LeafCfg)
    class LeafRes:
        @staticmethod
        async def build(cfg: LeafCfg) -> LeafPort:
            if fail_on == cfg.name:
                raise RuntimeError(f"Injected failure on {cfg.name}")
            if cancel_on == cfg.name:
                raise asyncio.CancelledError(f"Injected cancel on {cfg.name}")
            return _TrackedInstance(cfg.name, next_id(), events)  # type: ignore[return-value]

    @resource_type("dag.branch_res@1", provides=BranchPort, config=BranchCfg)
    class BranchRes:
        @staticmethod
        async def build(cfg: BranchCfg, deps: dict) -> BranchPort:
            if fail_on == "branch":
                raise RuntimeError("Injected branch failure")
            return _TrackedInstance("branch", next_id(), events, leaf=deps["leaf"])  # type: ignore[return-value]

    @resource_type("dag.isolated_branch_res@1", provides=BranchPort, config=IsolatedBranchCfg)
    class IsolatedBranchRes:
        @staticmethod
        async def build(cfg: IsolatedBranchCfg, deps: dict) -> BranchPort:
            return _TrackedInstance("iso_branch", next_id(), events, leaf=deps["leaf"])  # type: ignore[return-value]

    @resource_type("dag.root_res@1", provides=RootPort, config=RootCfg)
    class RootRes:
        @staticmethod
        async def build(cfg: RootCfg, deps: dict) -> RootPort:
            if fail_on == "root":
                raise RuntimeError("Injected root failure")
            if cancel_on == "root":
                raise asyncio.CancelledError("Injected root cancel")
            return _TrackedInstance(
                "root", next_id(), events, left=deps["left"], right=deps["right"]
            )  # type: ignore[return-value]

    @resource_type("dag.cyclic_res@1", provides=LeafPort, config=CyclicCfg)
    class CyclicRes:
        @staticmethod
        async def build(cfg: CyclicCfg, deps: dict) -> LeafPort:
            return _TrackedInstance("cyclic", next_id(), events)  # type: ignore[return-value]

    class OtherCfg(BaseModel):
        pass

    @resource_type("dag.other_res@1", provides=OtherPort, config=OtherCfg)
    class OtherRes:
        @staticmethod
        async def build(cfg: OtherCfg) -> OtherPort:
            class _Impl:
                def ping(self) -> str:
                    return "pong"

            return _Impl()

    catalog = Catalog()
    catalog.register_plugin(
        Plugin(
            key="dag.test",
            version="1.0.0",
            ports=(LeafPort, BranchPort, RootPort, OtherPort),
            resources=(LeafRes, BranchRes, IsolatedBranchRes, RootRes, CyclicRes, OtherRes),
        )
    )
    catalog.validate()
    return catalog


@pytest.mark.asyncio
async def test_diamond_dag_attempt_shared_dedup_and_strict_lifo_teardown():
    events: list[str] = []
    catalog = _build_dag_catalog(events)
    store = InMemoryResourceStore()

    leaf_id, left_id, right_id, root_id = uuid4(), uuid4(), uuid4(), uuid4()
    await store.create(
        SavedResource(
            resource_id=leaf_id,
            type_key="dag.leaf_res@1",
            name="D",
            owner_id="u1",
            config={"name": "D"},
        )
    )
    await store.create(
        SavedResource(
            resource_id=left_id,
            type_key="dag.branch_res@1",
            name="B",
            owner_id="u1",
            config={"leaf": str(leaf_id)},
        )
    )
    await store.create(
        SavedResource(
            resource_id=right_id,
            type_key="dag.branch_res@1",
            name="C",
            owner_id="u1",
            config={"leaf": str(leaf_id)},
        )
    )
    await store.create(
        SavedResource(
            resource_id=root_id,
            type_key="dag.root_res@1",
            name="A",
            owner_id="u1",
            config={"left": str(left_id), "right": str(right_id)},
        )
    )

    builder = ResourceDagBuilder(catalog, store)
    async with builder.build_resource(root_id, owner_id="u1") as root:
        # Diamond shared dependency D constructed ONCE and shared by both B and C!
        assert root.left.leaf is root.right.leaf
        assert root.left.leaf.instance_id == 1

    # Strict LIFO teardown order: reverse of construction order!
    built = [e.removeprefix("build:") for e in events if e.startswith("build:")]
    closed = [e.removeprefix("close:") for e in events if e.startswith("close:")]
    assert len(built) == 4  # D, B, C, A (D built once!)
    assert closed == list(reversed(built))


@pytest.mark.asyncio
async def test_edge_isolated_creates_distinct_instances_and_closes_all_in_lifo_order():
    events: list[str] = []
    catalog = _build_dag_catalog(events)
    store = InMemoryResourceStore()

    leaf_id, left_id, right_id, root_id = uuid4(), uuid4(), uuid4(), uuid4()
    await store.create(
        SavedResource(
            resource_id=leaf_id,
            type_key="dag.leaf_res@1",
            name="D",
            owner_id="u1",
            config={"name": "D"},
        )
    )
    await store.create(
        SavedResource(
            resource_id=left_id,
            type_key="dag.isolated_branch_res@1",
            name="B",
            owner_id="u1",
            config={"leaf": str(leaf_id)},
        )
    )
    await store.create(
        SavedResource(
            resource_id=right_id,
            type_key="dag.isolated_branch_res@1",
            name="C",
            owner_id="u1",
            config={"leaf": str(leaf_id)},
        )
    )
    await store.create(
        SavedResource(
            resource_id=root_id,
            type_key="dag.root_res@1",
            name="A",
            owner_id="u1",
            config={"left": str(left_id), "right": str(right_id)},
        )
    )

    builder = ResourceDagBuilder(catalog, store)
    async with builder.build_resource(root_id, owner_id="u1") as root:
        # EDGE_ISOLATED produces two distinct instances of D!
        assert root.left.leaf is not root.right.leaf
        assert root.left.leaf.instance_id != root.right.leaf.instance_id

    built = [e.removeprefix("build:") for e in events if e.startswith("build:")]
    closed = [e.removeprefix("close:") for e in events if e.startswith("close:")]
    assert len(built) == 5  # D#1, B, D#2, C, A
    assert closed == list(reversed(built))


@pytest.mark.asyncio
async def test_cycle_and_port_mismatch_and_owner_isolation_rejected_before_construction():
    events: list[str] = []
    catalog = _build_dag_catalog(events)
    store = InMemoryResourceStore()

    a_id, b_id, other_id, bad_branch_id = uuid4(), uuid4(), uuid4(), uuid4()
    await store.create(
        SavedResource(
            resource_id=a_id,
            type_key="dag.cyclic_res@1",
            name="A",
            owner_id="u1",
            config={"peer": str(b_id)},
        )
    )
    await store.create(
        SavedResource(
            resource_id=b_id,
            type_key="dag.cyclic_res@1",
            name="B",
            owner_id="u1",
            config={"peer": str(a_id)},
        )
    )
    await store.create(
        SavedResource(
            resource_id=other_id, type_key="dag.other_res@1", name="O", owner_id="u1", config={}
        )
    )
    await store.create(
        SavedResource(
            resource_id=bad_branch_id,
            type_key="dag.branch_res@1",
            name="Bad",
            owner_id="u1",
            config={"leaf": str(other_id)},
        )
    )

    builder = ResourceDagBuilder(catalog, store)
    with pytest.raises(CyclicResourceError):
        async with builder.build_resource(a_id, owner_id="u1"):
            pass
    assert events == []  # Zero construction occurred!

    with pytest.raises(ResourcePortMismatchError):
        async with builder.build_resource(bad_branch_id, owner_id="u1"):
            pass
    assert events == []

    with pytest.raises(ResourceAccessError):
        async with builder.build_resource(other_id, owner_id="other-user"):
            pass


@pytest.mark.asyncio
async def test_fault_injected_failure_and_cancellation_run_lifo_teardown():
    # Case 1: Root fails AFTER D, B, C have been built -> C, B, D tear down in LIFO order.
    events_fail: list[str] = []
    catalog_fail = _build_dag_catalog(events_fail, fail_on="root")
    store = InMemoryResourceStore()

    leaf_id, left_id, right_id, root_id = uuid4(), uuid4(), uuid4(), uuid4()
    await store.create(
        SavedResource(
            resource_id=leaf_id,
            type_key="dag.leaf_res@1",
            name="D",
            owner_id="u1",
            config={"name": "D"},
        )
    )
    await store.create(
        SavedResource(
            resource_id=left_id,
            type_key="dag.branch_res@1",
            name="B",
            owner_id="u1",
            config={"leaf": str(leaf_id)},
        )
    )
    await store.create(
        SavedResource(
            resource_id=right_id,
            type_key="dag.branch_res@1",
            name="C",
            owner_id="u1",
            config={"leaf": str(leaf_id)},
        )
    )
    await store.create(
        SavedResource(
            resource_id=root_id,
            type_key="dag.root_res@1",
            name="A",
            owner_id="u1",
            config={"left": str(left_id), "right": str(right_id)},
        )
    )

    with pytest.raises(RuntimeError, match="Injected root failure"):
        async with ResourceDagBuilder(catalog_fail, store).build_resource(root_id, owner_id="u1"):
            pass
    built = [e.removeprefix("build:") for e in events_fail if e.startswith("build:")]
    closed = [e.removeprefix("close:") for e in events_fail if e.startswith("close:")]
    assert len(built) == 3
    assert closed == list(reversed(built))

    # Case 2: CancelledError propagates AFTER LIFO cleanup!
    events_cancel: list[str] = []
    catalog_cancel = _build_dag_catalog(events_cancel, cancel_on="root")
    with pytest.raises(asyncio.CancelledError):
        async with ResourceDagBuilder(catalog_cancel, store).build_resource(root_id, owner_id="u1"):
            pass
    built_c = [e.removeprefix("build:") for e in events_cancel if e.startswith("build:")]
    closed_c = [e.removeprefix("close:") for e in events_cancel if e.startswith("close:")]
    assert len(built_c) == 3
    assert closed_c == list(reversed(built_c))


@pytest.mark.asyncio
async def test_httpx_client_pool_is_credential_free_and_drops_cookies():
    for forbidden in (
        "Authorization",
        "Cookie",
        "X-Api-Key",
        "X-Goog-Api-Key",
        "Proxy-Authorization",
        "X-Custom-Secret",
    ):
        with pytest.raises(ValueError, match="credential-free"):
            HttpxClientPool(default_headers={forbidden: "secret"})

    seen_cookies: list[str | None] = []
    seen_timeouts: list[object] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_cookies.append(request.headers.get("cookie"))
        seen_timeouts.append(request.extensions.get("timeout"))
        if request.url.path == "/boom":
            raise httpx.ConnectError("simulated network error")
        return httpx.Response(200, text="ok", headers={"Set-Cookie": "session=leaked"})

    pool = HttpxClientPool(
        default_timeout_seconds=12.5,
        default_headers={"User-Agent": "lumora-test/1.0"},
        transport=httpx.MockTransport(handler),
    )
    assert isinstance(pool, HttpClientPool)
    async with pool:
        r1, r2 = await asyncio.gather(
            pool.request("GET", "https://example.test/one"),
            pool.request("GET", "https://example.test/two"),
        )
        assert r1.status_code == 200 and r2.status_code == 200
        with pytest.raises(httpx.ConnectError):
            await pool.request("GET", "https://example.test/boom")
        r3 = await pool.request("GET", "https://example.test/three")
        assert r3.status_code == 200
    assert pool.is_closed
    assert seen_cookies == [None, None, None, None]
    # Omitting timeout_seconds MUST preserve pool default_timeout_seconds (12.5), never None!
    assert all(
        isinstance(t, dict) and t.get("connect") == 12.5 and t.get("read") == 12.5
        for t in seen_timeouts
    )


@pytest.mark.asyncio
async def test_nominal_port_subtype_root_request_and_real_tier2_rejection():
    import hashlib
    import hmac

    from lumora.catalog.loader import canonical_manifest_bytes
    from lumora.sdk import ManifestResource, PluginManifest, TrustTier
    from plugins.auth.plugin import PLUGIN as AUTH_PLUGIN

    key = b"tier2-test-key"

    class _HmacVerifier:
        def verify(self, payload: bytes, signature: str) -> bool:
            expected = hmac.new(key, payload, hashlib.sha256).hexdigest()
            return hmac.compare_digest(expected, signature)

    manifest = PluginManifest(
        key="ext.untrusted_res",
        version="1.0.0",
        trust_tier=TrustTier.UNTRUSTED_SANDBOX,
        resources=(
            ManifestResource(
                key="ext.remote_auth@1",
                provides=("lumora.http_auth@1",),
                config_schema={"type": "object", "properties": {}, "additionalProperties": False},
                supports_probe=True,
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
    catalog.register_plugin(AUTH_PLUGIN)
    catalog.register_manifest(signed.model_dump_json(), verifier=_HmacVerifier())
    catalog.validate()

    store = InMemoryResourceStore()
    bearer_id = uuid4()
    await store.create(
        SavedResource(
            resource_id=bearer_id,
            type_key="auth.static_bearer@1",
            name="Token",
            owner_id="u1",
            config={"token": "tok-abc"},
        )
    )
    tier2_id = uuid4()
    await store.create(
        SavedResource(
            resource_id=tier2_id,
            type_key="ext.remote_auth@1",
            name="Tier2 Auth",
            owner_id="u1",
            config={},
        )
    )

    builder = ResourceDagBuilder(catalog, store)
    req = RootRefRequest(name="auth", resource_id=bearer_id, required_port="lumora.http_auth@1")
    async with builder.build_roots((req,), owner_id="u1") as graph:
        auth = graph.get("auth")
        assert isinstance(auth, HttpAuth)
        assert isinstance(auth, BearerAuth)
        assert (await auth.headers())["Authorization"] == "Bearer tok-abc"

    # Real Tier-2 resource MUST be rejected with TrustTierViolationError in builder AND probe.
    with pytest.raises(TrustTierViolationError):
        async with builder.build_resource(tier2_id, owner_id="u1"):
            pass

    from lumora.resources.probe import ResourceProbeService

    probe = ResourceProbeService(catalog, store)
    with pytest.raises(TrustTierViolationError):
        await probe.probe_saved(tier2_id, owner_id="u1")
