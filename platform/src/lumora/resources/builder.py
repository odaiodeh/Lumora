"""Single-attempt AsyncExitStack Resource DAG builder with ATTEMPT_SHARED & EDGE_ISOLATED (K-03)."""

import annotationlib
import inspect
from collections.abc import AsyncIterator, Mapping
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass, field
from typing import Any
from uuid import UUID

from pydantic import JsonValue, ValidationError

from lumora.catalog import Catalog, RefFieldDescriptor
from lumora.resources.records import (
    CyclicResourceError,
    RefEdge,
    ResourceAccessError,
    ResourceDagError,
    ResourceNotFoundError,
    ResourcePortMismatchError,
    ResourceStore,
    ResourceValidationError,
    SavedResource,
    SecretCipher,
    collect_secret_strings,
    extract_ref_edges,
    format_validation_error,
    rehydrate_config,
)
from lumora.sdk import Scope, is_host_port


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


async def _invoke_closer(closer: Any) -> None:
    result = closer()
    if inspect.isawaitable(result):
        await result


async def _register_lifecycle(stack: AsyncExitStack, constructed: Any) -> Any:
    """Attach an async/sync context manager, async generator, or closeable to ``stack``."""
    if inspect.isasyncgen(constructed):
        try:
            instance = await constructed.__anext__()
        except BaseException:
            await constructed.aclose()
            raise

        async def _exit_agen(exc_type: Any, exc: BaseException | None, tb: Any) -> bool:
            try:
                if exc is not None:
                    try:
                        await constructed.athrow(exc)
                    except StopAsyncIteration:
                        return False
                    except BaseException as raised:
                        if raised is exc:
                            return False
                        raise
                    raise ResourceDagError(
                        "Resource async generator must not yield after an exception"
                    )
                try:
                    await constructed.__anext__()
                except StopAsyncIteration:
                    return False
                raise ResourceDagError("Resource async generator must yield exactly once")
            finally:
                await constructed.aclose()

        stack.push_async_exit(_exit_agen)
        return instance

    if hasattr(constructed, "__aenter__") and hasattr(constructed, "__aexit__"):
        return await stack.enter_async_context(constructed)

    if hasattr(constructed, "__enter__") and hasattr(constructed, "__exit__"):
        return stack.enter_context(constructed)

    aclose = getattr(constructed, "aclose", None)
    if callable(aclose):
        stack.push_async_callback(_invoke_closer, aclose)
        return constructed

    close = getattr(constructed, "close", None)
    if callable(close):
        stack.push_async_callback(_invoke_closer, close)
        return constructed

    return constructed


def _resolve_param_annotation(fn: Any, param: inspect.Parameter) -> Any:
    """Resolve a single parameter annotation without failing on unrelated unresolved hints."""
    ann = param.annotation
    if ann is inspect.Parameter.empty:
        return None
    if not isinstance(ann, str):
        return ann
    fn_globals = getattr(fn, "__globals__", None) or {}
    try:
        return eval(ann, fn_globals)  # noqa: S307
    except Exception:
        return None


def invoke_with_declared_host_ports(
    fn: Any,
    cfg: Any,
    deps: dict[str, Any],
    *,
    declared_host_ports: tuple[str, ...],
    available_host_ports: Mapping[str, object],
    catalog: Catalog,
    owner_label: str,
) -> Any:
    """Invoke a Resource callable with ONLY declared, verified keyword-only host ports."""
    sig = inspect.signature(fn, annotation_format=annotationlib.Format.FORWARDREF)
    params = sig.parameters
    kwargs: dict[str, Any] = {}

    if "deps" in params:
        kwargs["deps"] = deps

    short_name_owners: dict[str, list[str]] = {}
    for hp_key in declared_host_ports:
        short_name = hp_key.split("@", 1)[0].split(".")[-1]
        short_name_owners.setdefault(short_name, []).append(hp_key)

    for hp_key in declared_host_ports:
        if hp_key not in available_host_ports:
            raise ResourceDagError(
                f"{owner_label} requires declared @host_port {hp_key!r}, which was not supplied"
            )
        hp_instance = available_host_ports[hp_key]
        hp_proto = catalog.runtime_host_port(hp_key)
        if not isinstance(hp_instance, hp_proto):
            raise ResourcePortMismatchError(
                f"Supplied @host_port {hp_key!r} does not satisfy {hp_proto.__name__}"
            )
        short_name = hp_key.split("@", 1)[0].split(".")[-1]
        matched_param_name: str | None = None
        if hp_key in params:
            matched_param_name = hp_key
        elif short_name in params:
            if len(short_name_owners[short_name]) > 1:
                raise ResourceDagError(
                    f"{owner_label} has ambiguous host port short name {short_name!r} "
                    f"across declared host ports {short_name_owners[short_name]!r}"
                )
            matched_param_name = short_name

        if matched_param_name is not None:
            param = params[matched_param_name]
            if param.kind is not inspect.Parameter.KEYWORD_ONLY:
                raise ResourceDagError(
                    f"{owner_label} host port parameter {matched_param_name!r} "
                    "must be keyword-only (*, ...)"
                )
            if matched_param_name in kwargs:
                raise ResourceDagError(
                    f"{owner_label} parameter {matched_param_name!r} bound by multiple host ports"
                )
            annotated = _resolve_param_annotation(fn, param)
            if isinstance(annotated, type) and is_host_port(annotated):
                if not isinstance(hp_instance, annotated):
                    raise ResourcePortMismatchError(
                        f"Supplied @host_port {hp_key!r} does not satisfy parameter annotation "
                        f"{annotated.__name__}"
                    )
            kwargs[matched_param_name] = hp_instance

    return fn(cfg, **kwargs)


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
            dep_instance = await self._construct_node(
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
            deps[edge.concrete_path] = dep_instance

        raw_config: Mapping[str, JsonValue] = rec.config
        if rec.sealed_secrets:
            if self._cipher is None:
                raise ResourceValidationError(
                    f"Resource {resource_id} ({rec.type_key}) has sealed secrets "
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

        impl = self._catalog.runtime_resource(rec.type_key)
        build_fn = getattr(impl, "build", None)
        fn = build_fn if callable(build_fn) else impl
        if not callable(fn):
            raise ResourceDagError(
                f"Resource implementation {rec.type_key!r} is neither callable nor has .build()"
            )
        raw = invoke_with_declared_host_ports(
            fn,
            cfg,
            deps,
            declared_host_ports=desc.host_ports,
            available_host_ports=host_ports,
            catalog=self._catalog,
            owner_label=f"Resource {rec.type_key!r}",
        )
        if inspect.isawaitable(raw):
            raw = await raw
        instance = await _register_lifecycle(stack, raw)

        # Verify constructed instance satisfies EVERY declared @port AND the requested @port.
        provided_ports: tuple[type, ...] = getattr(impl, "__lumora_provided_ports__", ())
        for port_cls in provided_ports:
            if not isinstance(instance, port_cls):
                raise ResourcePortMismatchError(
                    f"Built resource {resource_id} ({rec.type_key}) does not implement "
                    f"declared @port {port_cls.__name__}"
                )
        if not isinstance(instance, required_proto):
            raise ResourcePortMismatchError(
                f"Built resource {resource_id} ({rec.type_key}) does not implement "
                f"requested @port {required_proto.__name__}"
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
    ) -> AsyncIterator[BuiltResourceGraph]:
        """Build a validated DAG of root Ref[P] dependencies with guaranteed LIFO teardown."""
        host_port_map = dict(host_ports or {})
        records, edges_by_id = await self._plan_and_validate(roots, owner_id=owner_id)
        shared_instances: dict[UUID, Any] = {}
        resolved_roots: dict[str, Any] = {}
        collected_secrets: set[str] = set()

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
        async with self.build_roots(roots, host_ports=host_ports, owner_id=owner_id) as graph:
            yield graph
