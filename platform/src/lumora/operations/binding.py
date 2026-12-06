"""Schema validation and declared host-port binding helpers for OperationInvoker (DP4)."""

import annotationlib
import inspect
from collections.abc import Mapping
from typing import Any

from jsonschema import Draft202012Validator, validators
from jsonschema import ValidationError as JsonSchemaValidationError
from pydantic import JsonValue
from referencing import Registry
from referencing.exceptions import Unresolvable

from lumora.catalog import Catalog
from lumora.catalog.shapes import validate_self_contained_schema
from lumora.operations.errors import OperationValidationError
from lumora.sdk import OperationContext, is_host_port

_STRICT_TYPE_CHECKER = Draft202012Validator.TYPE_CHECKER.redefine(
    "integer",
    lambda _checker, instance: isinstance(instance, int) and not isinstance(instance, bool),
)
_StrictDraft202012Validator = validators.extend(
    Draft202012Validator, type_checker=_STRICT_TYPE_CHECKER
)


def validate_against_local_schema(
    payload: JsonValue,
    schema: Mapping[str, JsonValue],
    *,
    label: str,
    error_cls: type[Exception],
) -> None:
    """Validate payload strictly against Draft 2020-12 JSON Schema using a local-only Registry."""
    schema_dict = dict(schema)
    validate_self_contained_schema(schema_dict, error_label=label, error_cls=error_cls)
    try:
        _StrictDraft202012Validator(schema_dict, registry=Registry()).validate(payload)
    except (JsonSchemaValidationError, Unresolvable) as exc:
        raise error_cls(f"{label} failed schema validation: {exc}") from None


def _resolve_param_annotation(fn: Any, param: inspect.Parameter) -> Any:
    ann = param.annotation
    if ann is inspect.Parameter.empty:
        return None
    if isinstance(ann, annotationlib.ForwardRef):
        ann = ann.__forward_arg__
    if not isinstance(ann, str):
        return ann
    parts = ann.strip().split(".")
    if not parts or not all(part.isidentifier() for part in parts):
        return None
    current: Any = (getattr(fn, "__globals__", None) or {}).get(parts[0])
    for attr in parts[1:]:
        if current is None:
            return None
        current = getattr(current, attr, None)
    return current


def build_host_port_kwargs(
    fn: Any,
    *,
    required_host_ports: tuple[str, ...],
    available_host_ports: Mapping[str, object],
    catalog: Catalog,
    owner_label: str,
) -> dict[str, Any]:
    """Bind verified, keyword-only @host_port instances for an Operation callable."""
    sig = inspect.signature(fn, annotation_format=annotationlib.Format.FORWARDREF)
    params = sig.parameters
    kwargs: dict[str, Any] = {}
    short_owners: dict[str, list[str]] = {}
    for hp_key in required_host_ports:
        short = hp_key.split("@", 1)[0].split(".")[-1]
        short_owners.setdefault(short, []).append(hp_key)

    for hp_key in required_host_ports:
        if hp_key not in available_host_ports:
            raise OperationValidationError(
                f"{owner_label} requires @host_port {hp_key!r}, which was not supplied"
            )
        hp_instance = available_host_ports[hp_key]
        hp_proto = catalog.runtime_host_port(hp_key)
        if not isinstance(hp_instance, hp_proto):
            raise OperationValidationError(
                f"Supplied @host_port {hp_key!r} does not satisfy {hp_proto.__name__}"
            )
        short = hp_key.split("@", 1)[0].split(".")[-1]
        matched: str | None = None
        if hp_key in params:
            matched = hp_key
        elif short in params:
            if len(short_owners[short]) > 1:
                raise OperationValidationError(
                    f"{owner_label} has ambiguous host port name {short!r}"
                )
            matched = short
        if matched is None:
            continue
        param = params[matched]
        if param.kind is not inspect.Parameter.KEYWORD_ONLY:
            raise OperationValidationError(
                f"{owner_label} host port parameter {matched!r} must be keyword-only"
            )
        annotated = _resolve_param_annotation(fn, param)
        if isinstance(annotated, type) and is_host_port(annotated):
            if not isinstance(hp_instance, annotated):
                raise OperationValidationError(
                    f"Supplied @host_port {hp_key!r} does not satisfy {annotated.__name__}"
                )
        kwargs[matched] = hp_instance
    return kwargs


def call_operation_fn(
    fn: Any,
    *,
    input_value: Any,
    cfg: Any,
    deps: Mapping[str, Any],
    ctx: OperationContext,
    host_kwargs: Mapping[str, Any],
) -> Any:
    """Invoke an Operation execute/reconcile callable with canonical named arguments."""
    sig = inspect.signature(fn, annotation_format=annotationlib.Format.FORWARDREF)
    params = sig.parameters
    kwargs: dict[str, Any] = dict(host_kwargs)
    if "ctx" in params:
        kwargs["ctx"] = ctx
    if "deps" in params:
        kwargs["deps"] = deps
    if "cfg" in params:
        kwargs["cfg"] = cfg
    if "input" in params:
        kwargs["input"] = input_value
        return fn(**kwargs)
    if "input_data" in params:
        kwargs["input_data"] = input_value
        return fn(**kwargs)
    return fn(input_value, **kwargs)
