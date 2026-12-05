"""Resource lifecycle attachment and declared host-port invocation helpers (K-03, K-08)."""

import annotationlib
import inspect
from collections.abc import Mapping
from contextlib import AsyncExitStack
from typing import Any

from lumora.catalog import Catalog
from lumora.resources.errors import ResourceDagError, ResourcePortMismatchError
from lumora.sdk import is_host_port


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
