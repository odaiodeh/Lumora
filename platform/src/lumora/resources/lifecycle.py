"""Resource lifecycle attachment and declared host-port invocation helpers (K-03, K-08)."""

import annotationlib
import inspect
from collections.abc import Mapping
from contextlib import AsyncExitStack
from typing import Any
from uuid import UUID

from lumora.catalog import Catalog
from lumora.resources.errors import ResourceDagError, ResourcePortMismatchError
from lumora.sdk import ConnectionTokenPort, PrincipalMode, get_host_port_metadata, is_host_port


class ResourceBoundConnectionTokenPort:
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


def bind_resource_host_ports(
    host_ports: Mapping[str, object] | None,
    *,
    declared_host_ports: tuple[str, ...],
    resource_id: UUID | None,
) -> dict[str, object]:
    """Return host ports with ConnectionTokenPort bound to ``resource_id`` when declared."""
    resolved = dict(host_ports or {})
    if resource_id is None:
        return resolved
    token_hp_key = get_host_port_metadata(ConnectionTokenPort).key
    raw_tokens = resolved.get(token_hp_key)
    if token_hp_key in declared_host_ports and isinstance(raw_tokens, ConnectionTokenPort):
        resolved[token_hp_key] = ResourceBoundConnectionTokenPort(raw_tokens, resource_id)
    return resolved


async def _invoke_closer(closer: Any) -> None:
    result = closer()
    if inspect.isawaitable(result):
        await result


async def register_lifecycle(stack: AsyncExitStack, constructed: Any) -> Any:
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
    """Safely resolve a parameter annotation (including dotted ForwardRefs) without eval()."""
    ann = param.annotation
    if ann is inspect.Parameter.empty:
        return None
    if isinstance(ann, annotationlib.ForwardRef):
        ann = ann.__forward_arg__
    if not isinstance(ann, str):
        return ann
    dotted = ann.strip()
    parts = dotted.split(".")
    if not parts or not all(part.isidentifier() for part in parts):
        return None
    fn_globals = getattr(fn, "__globals__", None) or {}
    current: Any = fn_globals.get(parts[0])
    for attr in parts[1:]:
        if current is None:
            return None
        current = getattr(current, attr, None)
    return current


def resolve_declared_host_port_kwargs(
    fn: Any,
    *,
    declared_host_ports: tuple[str, ...],
    available_host_ports: Mapping[str, object],
    catalog: Catalog,
    owner_label: str,
    error_cls: type[Exception] = ResourceDagError,
    mismatch_error_cls: type[Exception] = ResourcePortMismatchError,
) -> dict[str, Any]:
    """Resolve and runtime-verify declared keyword-only @host_port kwargs for any role callable."""
    sig = inspect.signature(fn, annotation_format=annotationlib.Format.FORWARDREF)
    params = sig.parameters
    kwargs: dict[str, Any] = {}
    short_name_owners: dict[str, list[str]] = {}
    for hp_key in declared_host_ports:
        short_name = hp_key.split("@", 1)[0].split(".")[-1]
        short_name_owners.setdefault(short_name, []).append(hp_key)

    for hp_key in declared_host_ports:
        if hp_key not in available_host_ports:
            raise error_cls(
                f"{owner_label} requires declared @host_port {hp_key!r}, which was not supplied"
            )
        hp_instance = available_host_ports[hp_key]
        hp_proto = catalog.runtime_host_port(hp_key)
        if not isinstance(hp_instance, hp_proto):
            raise mismatch_error_cls(
                f"Supplied @host_port {hp_key!r} does not satisfy {hp_proto.__name__}"
            )
        short_name = hp_key.split("@", 1)[0].split(".")[-1]
        matched_param_name: str | None = None
        if hp_key in params:
            matched_param_name = hp_key
        elif short_name in params:
            if len(short_name_owners[short_name]) > 1:
                raise error_cls(
                    f"{owner_label} has ambiguous host port short name {short_name!r} "
                    f"across declared host ports {short_name_owners[short_name]!r}"
                )
            matched_param_name = short_name

        if matched_param_name is None:
            continue
        param = params[matched_param_name]
        if param.kind is not inspect.Parameter.KEYWORD_ONLY:
            raise error_cls(
                f"{owner_label} host port parameter {matched_param_name!r} "
                "must be keyword-only (*, ...)"
            )
        if matched_param_name in kwargs:
            raise error_cls(
                f"{owner_label} parameter {matched_param_name!r} bound by multiple host ports"
            )
        annotated = _resolve_param_annotation(fn, param)
        if isinstance(annotated, type) and is_host_port(annotated):
            if not isinstance(hp_instance, annotated):
                raise mismatch_error_cls(
                    f"Supplied @host_port {hp_key!r} does not satisfy parameter annotation "
                    f"{annotated.__name__}"
                )
        kwargs[matched_param_name] = hp_instance
    return kwargs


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
    kwargs = resolve_declared_host_port_kwargs(
        fn,
        declared_host_ports=declared_host_ports,
        available_host_ports=available_host_ports,
        catalog=catalog,
        owner_label=owner_label,
    )
    if "deps" in sig.parameters:
        kwargs["deps"] = deps
    return fn(cfg, **kwargs)
