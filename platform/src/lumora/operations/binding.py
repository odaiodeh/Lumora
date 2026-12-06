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
from lumora.resources.lifecycle import resolve_declared_host_port_kwargs
from lumora.sdk import OperationContext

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


def build_host_port_kwargs(
    fn: Any,
    *,
    required_host_ports: tuple[str, ...],
    available_host_ports: Mapping[str, object],
    catalog: Catalog,
    owner_label: str,
) -> dict[str, Any]:
    """Bind verified, keyword-only @host_port instances for an Operation callable."""
    return resolve_declared_host_port_kwargs(
        fn,
        declared_host_ports=required_host_ports,
        available_host_ports=available_host_ports,
        catalog=catalog,
        owner_label=owner_label,
        error_cls=OperationValidationError,
        mismatch_error_cls=OperationValidationError,
    )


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
