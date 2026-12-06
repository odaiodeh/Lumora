"""Single-attempt AsyncExitStack Resource DAG builder with ATTEMPT_SHARED & EDGE_ISOLATED (K-03)."""

import inspect
from collections.abc import AsyncIterator, Mapping
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass, field
from typing import Any
from uuid import UUID

from pydantic import JsonValue, ValidationError

from lumora.catalog import Catalog, RefFieldDescriptor
from lumora.resources.errors import (
    CyclicResourceError,
    ResourceAccessError,
    ResourceDagError,
    ResourceNotFoundError,
    ResourcePortMismatchError,
    ResourceValidationError,
    format_validation_error,
)
from lumora.resources.lifecycle import invoke_with_declared_host_ports, register_lifecycle
from lumora.resources.refs import (
    RefEdge,
    extract_ref_edges,
)
from lumora.resources.secrets import (
    SecretCipher,
    collect_secret_strings,
    rehydrate_config,
)
from lumora.resources.store import (
    ResourceStore,
    SavedResource,
)
from lumora.sdk import ConnectionTokenPort, PrincipalMode, Scope, get_host_port_metadata


class _ResourceBoundConnectionTokenPort:
    """Pins resource_id on ConnectionTokenPort so each Auth Connector resolves its own grant."""

    def __init__(self, delegate: ConnectionTokenPort, resource_id: UUID) -> None:
        self._delegate = delegate
        self._resource_id = resource_id

    async def get_bearer_token(
        self,
        *,
        provider_key: str,
        principal_mode: PrincipalMode,
        required_scopes: tuple[str, ...] = (),
        connection_id: UUID | None = None,
        resource_id: UUID | None = None,
    ) -> str:
        if resource_id is not None and resource_id != self._resource_id:
            raise PermissionError(
                f"Resource-bound ConnectionTokenPort cannot switch resource_id from "
                f"{self._resource_id} to {resource_id}"
            )
        return await self._delegate.get_bearer_token(
            provider_key=provider_key,
            principal_mode=principal_mode,
            required_scopes=required_scopes,
            connection_id=connection_id,
            resource_id=self._resource_id,
        )


@dataclass(frozen=True)
class RootRefRequest:
    """Named root dependency edge requested by an Operation attempt or probe."""

    name: str
    resource_id: UUID
    required_port: str
    scope: Scope = Scope.ATTEMPT_SHARED


@dataclass(frozen=True)
class BuiltResourceGraph:
    """Resolved live Resource instances owned by one attempt's AsyncExitStack."""

    roots: Mapping[str, Any]
    shared_instances: Mapping[UUID, Any]
    secrets: frozenset[str] = field(default_factory=frozenset, repr=False)

    def get(self, name: str) -> Any:
        return self.roots[name]


class ResourceDagBuilder:
    """Validates and builds transitive Ref[Port] DAGs bottom-up inside ONE AsyncExitStack."""

    def __init__(
        self,
        catalog: Catalog,
        source: ResourceStore | Mapping[UUID, SavedResource],
        *,
        cipher: SecretCipher | None = None,
    ) -> None:
        self._catalog = catalog
        self._source = source
        self._cipher = cipher

    async def _load_resource(
        self,
        resource_id: UUID,
        *,
        owner_id: str | None,
        cache: dict[UUID, SavedResource],
    ) -> SavedResource:
        if resource_id in cache:
            return cache[resource_id]
        if isinstance(self._source, Mapping):
            rec = self._source.get(resource_id)
            if rec is not None:
                rec = rec.model_copy(deep=True)
        else:
            rec = await self._source.get(resource_id)
        if rec is None:
            raise ResourceNotFoundError(f"Resource {resource_id} not found")
        if owner_id is not None and rec.owner_id != owner_id:
            raise ResourceAccessError(f"Resource {resource_id} is not accessible to caller")
        cache[resource_id] = rec
        return rec

    async def _plan_and_validate(
        self,
        roots: tuple[RootRefRequest, ...],
        *,
        owner_id: str | None,
    ) -> tuple[dict[UUID, SavedResource], dict[UUID, tuple[RefEdge, ...]]]:
        """Load transitive Ref[P] closure, verify ports/tiers, and reject cycles fail-closed."""
        records: dict[UUID, SavedResource] = {}
        edges_by_id: dict[UUID, tuple[RefEdge, ...]] = {}
        visiting: set[UUID] = set()
        visited: set[UUID] = set()

        async def visit(resource_id: UUID, required_port: str | None) -> None:
            if resource_id in visiting:
                raise CyclicResourceError(
                    f"Cyclic Ref[Port] dependency detected involving resource {resource_id}"
                )
            rec = await self._load_resource(resource_id, owner_id=owner_id, cache=records)
            desc = self._catalog.resource(rec.type_key)
            # Enforce Tier-1 Control-Plane / worker runtime binding check up front.
            self._catalog.runtime_resource(rec.type_key)
            if required_port is not None and not any(
                self._catalog.port_satisfies(provided, required_port) for provided in desc.provides
            ):
                raise ResourcePortMismatchError(
                    f"Resource {resource_id} ({rec.type_key}) provides {desc.provides!r}, "
                    f"which does not satisfy required port {required_port!r}"
                )
            if resource_id in visited:
                return

            visiting.add(resource_id)
            ref_edges = extract_ref_edges(rec.config, desc.ref_fields)
            edges_by_id[resource_id] = ref_edges
            for edge in ref_edges:
                await visit(edge.target_id, edge.required_port)
            visiting.remove(resource_id)
            visited.add(resource_id)

        for req in roots:
            await visit(req.resource_id, req.required_port)

        return records, edges_by_id

    def _rehydrate_and_validate_config(
        self,
        rec: SavedResource,
        collected_secrets: set[str],
    ) -> Any:
        raw_config: Mapping[str, JsonValue] = rec.config
        if rec.sealed_secrets:
            if self._cipher is None:
                raise ResourceValidationError(
                    f"Resource {rec.resource_id} ({rec.type_key}) has sealed secrets "
                    "but no SecretCipher was configured"
                )
            hydrated, unsealed = rehydrate_config(rec.config, rec.sealed_secrets, self._cipher)
            collected_secrets.update(unsealed)
            raw_config = hydrated
        cfg_model = self._catalog.runtime_config_model("resource", rec.type_key)
        try:
            cfg = cfg_model.model_validate(raw_config)
        except ValidationError as exc:
            raise ResourceValidationError(format_validation_error(rec.type_key, exc)) from None
        collected_secrets.update(collect_secret_strings(cfg))
        return cfg

    @staticmethod
    def _verify_built_ports(
        instance: Any,
        *,
        resource_id: UUID,
        type_key: str,
        impl: Any,
        required_proto: type,
    ) -> None:
        for port_cls in getattr(impl, "__lumora_provided_ports__", ()):
            if not isinstance(instance, port_cls):
                raise ResourcePortMismatchError(
                    f"Built resource {resource_id} ({type_key}) does not implement "
                    f"declared @port {port_cls.__name__}"
                )
        if not isinstance(instance, required_proto):
            raise ResourcePortMismatchError(
                f"Built resource {resource_id} ({type_key}) does not implement "
                f"requested @port {required_proto.__name__}"
            )

    async def _construct_node(
        self,
        resource_id: UUID,
        *,
        required_port: str,
        scope: Scope,
        records: Mapping[UUID, SavedResource],
        edges_by_id: Mapping[UUID, tuple[RefEdge, ...]],
        shared_instances: dict[UUID, Any],
        collected_secrets: set[str],
        host_ports: Mapping[str, object],
        stack: AsyncExitStack,
    ) -> Any:
        required_proto = self._catalog.runtime_port(required_port)
        if scope is Scope.ATTEMPT_SHARED and resource_id in shared_instances:
            cached = shared_instances[resource_id]
            if not isinstance(cached, required_proto):
                raise ResourcePortMismatchError(
                    f"Built resource {resource_id} does not implement requested @port "
                    f"{required_proto.__name__}"
                )
            return cached

        rec = records[resource_id]
        desc = self._catalog.resource(rec.type_key)
        deps: dict[str, Any] = {}
        for edge in edges_by_id[resource_id]:
            deps[edge.concrete_path] = await self._construct_node(
                edge.target_id,
                required_port=edge.required_port,
                scope=edge.scope,
                records=records,
                edges_by_id=edges_by_id,
                shared_instances=shared_instances,
                collected_secrets=collected_secrets,
                host_ports=host_ports,
                stack=stack,
            )

        cfg = self._rehydrate_and_validate_config(rec, collected_secrets)
        impl = self._catalog.runtime_resource(rec.type_key)
        build_fn = getattr(impl, "build", None)
        fn = build_fn if callable(build_fn) else impl
        if not callable(fn):
            raise ResourceDagError(
                f"Resource implementation {rec.type_key!r} is neither callable nor has .build()"
            )
        token_hp_key = get_host_port_metadata(ConnectionTokenPort).key
        node_host_ports: Mapping[str, object] = host_ports
        raw_tokens = host_ports.get(token_hp_key)
        if token_hp_key in desc.host_ports and isinstance(raw_tokens, ConnectionTokenPort):
            node_host_ports = {
                **host_ports,
                token_hp_key: _ResourceBoundConnectionTokenPort(raw_tokens, resource_id),
            }
        raw = invoke_with_declared_host_ports(
            fn,
            cfg,
            deps,
            declared_host_ports=desc.host_ports,
            available_host_ports=node_host_ports,
            catalog=self._catalog,
            owner_label=f"Resource {rec.type_key!r}",
        )
        if inspect.isawaitable(raw):
            raw = await raw
        instance = await register_lifecycle(stack, raw)
        self._verify_built_ports(
            instance,
            resource_id=resource_id,
            type_key=rec.type_key,
            impl=impl,
            required_proto=required_proto,
        )
        if scope is Scope.ATTEMPT_SHARED:
            shared_instances[resource_id] = instance
        return instance

    @asynccontextmanager
    async def build_roots(
        self,
        roots: tuple[RootRefRequest, ...],
        *,
        host_ports: Mapping[str, object] | None = None,
        owner_id: str | None = None,
        secret_sink: set[str] | None = None,
    ) -> AsyncIterator[BuiltResourceGraph]:
        """Build a validated DAG of root Ref[P] dependencies with guaranteed LIFO teardown."""
        host_port_map = dict(host_ports or {})
        records, edges_by_id = await self._plan_and_validate(roots, owner_id=owner_id)
        shared_instances: dict[UUID, Any] = {}
        resolved_roots: dict[str, Any] = {}
        collected_secrets: set[str] = secret_sink if secret_sink is not None else set()

        async with AsyncExitStack() as stack:
            for req in roots:
                resolved_roots[req.name] = await self._construct_node(
                    req.resource_id,
                    required_port=req.required_port,
                    scope=req.scope,
                    records=records,
                    edges_by_id=edges_by_id,
                    shared_instances=shared_instances,
                    collected_secrets=collected_secrets,
                    host_ports=host_port_map,
                    stack=stack,
                )
            yield BuiltResourceGraph(
                roots=resolved_roots,
                shared_instances=shared_instances,
                secrets=frozenset(collected_secrets),
            )

    @asynccontextmanager
    async def build_resource(
        self,
        resource_id: UUID,
        *,
        required_port: str | None = None,
        scope: Scope = Scope.ATTEMPT_SHARED,
        host_ports: Mapping[str, object] | None = None,
        owner_id: str | None = None,
    ) -> AsyncIterator[Any]:
        """Build a single saved Resource and its transitive DAG with guaranteed LIFO teardown."""
        if required_port is None:
            cache: dict[UUID, SavedResource] = {}
            rec = await self._load_resource(resource_id, owner_id=owner_id, cache=cache)
            desc = self._catalog.resource(rec.type_key)
            required_port = desc.provides[0]
        req = RootRefRequest(
            name="root",
            resource_id=resource_id,
            required_port=required_port,
            scope=scope,
        )
        async with self.build_roots((req,), host_ports=host_ports, owner_id=owner_id) as graph:
            yield graph.roots["root"]

    @asynccontextmanager
    async def build_dependencies_for_config(
        self,
        ref_fields: tuple[RefFieldDescriptor, ...],
        config: Mapping[str, JsonValue],
        *,
        host_ports: Mapping[str, object] | None = None,
        owner_id: str | None = None,
        secret_sink: set[str] | None = None,
    ) -> AsyncIterator[BuiltResourceGraph]:
        """Build all Ref[P] dependencies declared in a canonical wire Resource/Operation config."""
        edges = extract_ref_edges(config, ref_fields)
        roots = tuple(
            RootRefRequest(
                name=edge.concrete_path,
                resource_id=edge.target_id,
                required_port=edge.required_port,
                scope=edge.scope,
            )
            for edge in edges
        )
        async with self.build_roots(
            roots, host_ports=host_ports, owner_id=owner_id, secret_sink=secret_sink
        ) as graph:
            yield graph
