"""Closed 3 execution role decorators: @resource_type, @operation_type, @coordinator_type (K-02)."""

import dataclasses
from collections.abc import Callable
from enum import StrEnum
from typing import Annotated, Any, get_args, get_origin, get_type_hints, is_typeddict

from pydantic import BaseModel, Field, JsonValue

from lumora.sdk.contracts import Contract, get_contract_metadata, is_contract
from lumora.sdk.effects import Effects, Mediation
from lumora.sdk.keys import NonNegStrictInt, SdkModel, validate_versioned_key
from lumora.sdk.ports import get_host_port_metadata, get_port_metadata, is_host_port, is_port
from lumora.sdk.refs import Ref
from lumora.sdk.shapes import ShapeRule
from lumora.sdk.slots import ProgramSlot, Slot

_RESOURCE_SPEC_ATTR = "__lumora_resource__"
_OPERATION_SPEC_ATTR = "__lumora_operation__"
_COORDINATOR_SPEC_ATTR = "__lumora_coordinator__"
_RECONCILE_HANDLER_ATTR = "__lumora_reconcile__"


class ProbeStatus(StrEnum):
    """Outcome of Resource.probe() live connection test (K-03)."""

    OK = "ok"
    DEGRADED = "degraded"
    FAILED = "failed"


class ProbeResult(SdkModel):
    """Structured result returned by Resource.probe(cfg, deps)."""

    status: ProbeStatus
    message: str = ""
    latency_ms: int | None = Field(default=None, ge=0)
    details: dict[str, JsonValue] = Field(default_factory=dict)


class ReconcileOutcome(StrEnum):
    """Authoritative outcome returned by an @op.reconcile handler (K-10, B-04)."""

    SUCCEEDED = "succeeded"
    FAILED = "failed"
    STILL_UNKNOWN = "still_unknown"


class ReconcileResult(SdkModel):
    """Structured outcome from reconciling an Effects.RECONCILABLE operation."""

    outcome: ReconcileOutcome
    output: JsonValue = None
    actual_cost_microusd: NonNegStrictInt | None = None
    message: str = ""


class ResourceSpec(SdkModel):
    """Frozen declaration metadata attached by @resource_type."""

    key: str
    provides: tuple[str, ...]
    host_ports: tuple[str, ...] = ()
    title: str
    description: str = ""
    supports_probe: bool = False


class OperationSpec(SdkModel):
    """Frozen declaration metadata attached by @operation_type."""

    key: str
    implements: tuple[str, ...]
    effects: Effects = Effects.UNSAFE
    mediation: Mediation = Mediation.NONE
    host_ports: tuple[str, ...] = ()
    shape_rules: tuple[ShapeRule, ...] = ()
    tags: tuple[str, ...] = ()
    title: str
    description: str = ""


class CoordinatorSpec(SdkModel):
    """Frozen declaration metadata attached by @coordinator_type."""

    key: str
    implements: str
    tags: tuple[str, ...] = ()
    title: str
    description: str = ""


def _scan_annotation_for_connectors(
    annotation: Any,
    *,
    visited_types: set[type],
) -> tuple[bool, bool]:
    """Return ``(has_ref, has_slot)`` found anywhere inside a type annotation."""
    if annotation is None:
        return False, False
    if isinstance(annotation, type):
        if issubclass(annotation, Ref):
            return True, False
        if issubclass(annotation, (Slot, ProgramSlot)):
            return False, True
        if issubclass(annotation, BaseModel):
            if annotation in visited_types:
                return False, False
            visited_types.add(annotation)
            has_ref = False
            has_slot = False
            for field_info in annotation.model_fields.values():
                r, s = _scan_annotation_for_connectors(
                    field_info.annotation, visited_types=visited_types
                )
                has_ref = has_ref or r
                has_slot = has_slot or s
            return has_ref, has_slot
        if dataclasses.is_dataclass(annotation) or is_typeddict(annotation):
            if annotation in visited_types:
                return False, False
            visited_types.add(annotation)
            has_ref = False
            has_slot = False
            try:
                hints = get_type_hints(annotation, include_extras=True)
            except Exception:
                hints = getattr(annotation, "__annotations__", {})
            for field_type in hints.values():
                r, s = _scan_annotation_for_connectors(field_type, visited_types=visited_types)
                has_ref = has_ref or r
                has_slot = has_slot or s
            return has_ref, has_slot
        return False, False

    origin = get_origin(annotation)
    if origin is Annotated:
        args = get_args(annotation)
        return (
            _scan_annotation_for_connectors(args[0], visited_types=visited_types)
            if args
            else (False, False)
        )
    if isinstance(origin, type):
        if issubclass(origin, Ref):
            return True, False
        if issubclass(origin, (Slot, ProgramSlot)):
            return False, True

    has_ref = False
    has_slot = False
    for arg in get_args(annotation):
        r, s = _scan_annotation_for_connectors(arg, visited_types=visited_types)
        has_ref = has_ref or r
        has_slot = has_slot or s
    return has_ref, has_slot


def _validate_config_model(
    config: type[BaseModel],
    *,
    role: str,
    allow_refs: bool,
    allow_slots: bool,
) -> None:
    if not (isinstance(config, type) and issubclass(config, BaseModel) and config is not BaseModel):
        raise TypeError(
            f"@{role} config= must be a concrete Pydantic BaseModel subclass, got {config!r}"
        )
    has_ref, has_slot = _scan_annotation_for_connectors(config, visited_types=set())
    if not allow_slots and has_slot:
        raise TypeError(
            f"@{role} config {config.__name__} cannot contain Slot/ProgramSlot fields (K-02)"
        )
    if not allow_refs and has_ref:
        raise TypeError(
            f"@{role} config {config.__name__} cannot contain live Ref[Port] fields (K-02)"
        )


def _own_attr(obj: object, attr: str) -> Any:
    if isinstance(obj, type):
        return obj.__dict__.get(attr)
    return getattr(obj, attr, None)


def is_resource_type(obj: object) -> bool:
    return isinstance(_own_attr(obj, _RESOURCE_SPEC_ATTR), ResourceSpec)


def get_resource_spec(obj: object) -> ResourceSpec:
    spec = _own_attr(obj, _RESOURCE_SPEC_ATTR)
    if not isinstance(spec, ResourceSpec):
        raise TypeError(f"{obj!r} is not decorated with @resource_type")
    return spec


def is_operation_type(obj: object) -> bool:
    return isinstance(_own_attr(obj, _OPERATION_SPEC_ATTR), OperationSpec)


def get_operation_spec(obj: object) -> OperationSpec:
    spec = _own_attr(obj, _OPERATION_SPEC_ATTR)
    if not isinstance(spec, OperationSpec):
        raise TypeError(f"{obj!r} is not decorated with @operation_type")
    return spec


def is_coordinator_type(obj: object) -> bool:
    return isinstance(_own_attr(obj, _COORDINATOR_SPEC_ATTR), CoordinatorSpec)


def get_coordinator_spec(obj: object) -> CoordinatorSpec:
    spec = _own_attr(obj, _COORDINATOR_SPEC_ATTR)
    if not isinstance(spec, CoordinatorSpec):
        raise TypeError(f"{obj!r} is not decorated with @coordinator_type")
    return spec


def get_config_model(obj: object) -> type[BaseModel]:
    model = _own_attr(obj, "__lumora_config_model__")
    if not (isinstance(model, type) and issubclass(model, BaseModel)):
        raise TypeError(f"{obj!r} does not expose a Lumora config model")
    return model


def get_reconcile_handler(obj: object) -> Callable[..., Any] | None:
    handler = _own_attr(obj, _RECONCILE_HANDLER_ATTR)
    if handler is not None:
        return handler
    method = getattr(obj, "reconcile", None)
    if callable(method) and not getattr(method, "__is_reconcile_registrar__", False):
        return method
    return None


def _collect_host_port_keys(
    host_ports: type | tuple[type, ...],
    *,
    role: str,
    validated_key: str,
) -> tuple[tuple[type, ...], tuple[str, ...]]:
    hp_tuple = (host_ports,) if isinstance(host_ports, type) else tuple(host_ports)
    hp_keys: list[str] = []
    for hp_cls in hp_tuple:
        if not is_host_port(hp_cls):
            raise TypeError(
                f"@{role} {validated_key!r} host_ports= entry {hp_cls!r} must be a @host_port"
            )
        hp_key = get_host_port_metadata(hp_cls).key
        if hp_key in hp_keys:
            raise ValueError(f"Duplicate @host_port {hp_key!r} in @{role} {validated_key!r}")
        hp_keys.append(hp_key)
    return hp_tuple, tuple(hp_keys)


def resource_type[T: Any](
    key: str,
    *,
    provides: type | tuple[type, ...],
    config: type[BaseModel],
    host_ports: type | tuple[type, ...] = (),
    title: str | None = None,
    description: str = "",
) -> Callable[[T], T]:
    """Declare a @resource_type providing >= 1 @port Protocols (K-02, K-03)."""
    validated_key = validate_versioned_key(key, kind="resource_type")
    port_tuple = (provides,) if isinstance(provides, type) else tuple(provides)
    if not port_tuple:
        raise ValueError(f"@resource_type {validated_key!r} must provide at least one @port")
    port_keys: list[str] = []
    for port_cls in port_tuple:
        if not is_port(port_cls):
            raise TypeError(
                f"@resource_type {validated_key!r} provides= entry {port_cls!r} must be a @port"
            )
        port_key = get_port_metadata(port_cls).key
        if port_key in port_keys:
            raise ValueError(f"Duplicate @port {port_key!r} in @resource_type {validated_key!r}")
        port_keys.append(port_key)

    hp_tuple, hp_keys = _collect_host_port_keys(
        host_ports, role="resource_type", validated_key=validated_key
    )
    _validate_config_model(config, role="resource_type", allow_refs=True, allow_slots=False)

    def decorator(target: T) -> T:
        if is_operation_type(target) or is_coordinator_type(target):
            raise TypeError(f"{target!r} already declares another Lumora execution role")
        supports_probe = callable(getattr(target, "probe", None))
        spec = ResourceSpec(
            key=validated_key,
            provides=tuple(port_keys),
            host_ports=hp_keys,
            title=str(title or getattr(target, "__name__", validated_key)),
            description=description or (getattr(target, "__doc__", None) or "").strip(),
            supports_probe=supports_probe,
        )
        setattr(target, _RESOURCE_SPEC_ATTR, spec)
        setattr(target, "__lumora_config_model__", config)
        setattr(target, "__lumora_provided_ports__", port_tuple)
        setattr(target, "__lumora_host_ports__", hp_tuple)
        return target

    return decorator


def _collect_contract_keys(
    implements: type[Contract[Any, Any, Any]] | tuple[type[Contract[Any, Any, Any]], ...],
    *,
    validated_key: str,
) -> tuple[tuple[type[Contract[Any, Any, Any]], ...], tuple[str, ...]]:
    contract_tuple = (implements,) if isinstance(implements, type) else tuple(implements)
    if not contract_tuple:
        raise ValueError(f"@operation_type {validated_key!r} must implement at least one @contract")
    contract_keys: list[str] = []
    for contract_cls in contract_tuple:
        if not is_contract(contract_cls):
            raise TypeError(
                f"@operation_type {validated_key!r} implements= entry {contract_cls!r} "
                "must be a @contract"
            )
        contract_key = get_contract_metadata(contract_cls).key
        if contract_key in contract_keys:
            raise ValueError(
                f"Duplicate @contract {contract_key!r} in @operation_type {validated_key!r}"
            )
        contract_keys.append(contract_key)
    return contract_tuple, tuple(contract_keys)


def operation_type[T: Any](
    key: str,
    *,
    implements: type[Contract[Any, Any, Any]] | tuple[type[Contract[Any, Any, Any]], ...],
    config: type[BaseModel],
    effects: Effects = Effects.UNSAFE,
    mediation: Mediation = Mediation.NONE,
    host_ports: tuple[type, ...] = (),
    shape_rules: tuple[ShapeRule, ...] = (),
    tags: tuple[str, ...] = (),
    title: str | None = None,
    description: str = "",
) -> Callable[[T], T]:
    """Declare a bounded @operation_type (fail-closed defaults: UNSAFE, NONE; K-02, K-10)."""
    validated_key = validate_versioned_key(key, kind="operation_type")
    if not isinstance(effects, Effects):
        raise TypeError(f"effects must be Effects enum, got {effects!r}")
    if not isinstance(mediation, Mediation):
        raise TypeError(f"mediation must be Mediation enum, got {mediation!r}")

    contract_tuple, contract_keys = _collect_contract_keys(implements, validated_key=validated_key)
    _, host_port_keys = _collect_host_port_keys(
        host_ports, role="operation_type", validated_key=validated_key
    )

    contract_key_set = set(contract_keys)
    validated_rules = tuple(shape_rules)
    for idx, rule in enumerate(validated_rules):
        if not isinstance(rule, ShapeRule):
            raise TypeError(f"shape_rules[{idx}] must be ShapeRule, got {rule!r}")
        if rule.contract is not None and rule.contract not in contract_key_set:
            raise ValueError(
                f"ShapeRule[{idx}] selects contract {rule.contract!r}, which is not declared "
                f"in @operation_type {validated_key!r} implements={list(contract_keys)!r}"
            )

    _validate_config_model(config, role="operation_type", allow_refs=True, allow_slots=False)

    def decorator(target: T) -> T:
        if is_resource_type(target) or is_coordinator_type(target):
            raise TypeError(f"{target!r} already declares another Lumora execution role")
        spec = OperationSpec(
            key=validated_key,
            implements=tuple(contract_keys),
            effects=effects,
            mediation=mediation,
            host_ports=tuple(host_port_keys),
            shape_rules=validated_rules,
            tags=tuple(str(t) for t in tags),
            title=str(title or getattr(target, "__name__", validated_key)),
            description=description or (getattr(target, "__doc__", None) or "").strip(),
        )
        setattr(target, _OPERATION_SPEC_ATTR, spec)
        setattr(target, "__lumora_config_model__", config)
        setattr(target, "__lumora_implemented_contracts__", contract_tuple)
        setattr(target, "__lumora_host_port_types__", tuple(host_ports))

        if not hasattr(target, "reconcile"):

            def _register_reconcile(fn: Callable[..., Any]) -> Callable[..., Any]:
                if effects is not Effects.RECONCILABLE:
                    raise TypeError(
                        f"@op.reconcile is only valid on Effects.RECONCILABLE operations "
                        f"({validated_key!r} declares {effects.value!r})"
                    )
                setattr(target, _RECONCILE_HANDLER_ATTR, fn)
                return fn

            setattr(_register_reconcile, "__is_reconcile_registrar__", True)
            setattr(target, "reconcile", _register_reconcile)
        return target

    return decorator


def coordinator_type[T: Any](
    key: str,
    *,
    implements: type[Contract[Any, Any, Any]],
    config: type[BaseModel],
    tags: tuple[str, ...] = (),
    title: str | None = None,
    description: str = "",
) -> Callable[[T], T]:
    """Declare a durable Program @coordinator_type implementing exactly 1 @contract (K-02)."""
    validated_key = validate_versioned_key(key, kind="coordinator_type")
    if not is_contract(implements):
        raise TypeError(
            f"@coordinator_type {validated_key!r} implements= must be a single @contract, "
            f"got {implements!r}"
        )
    contract_key = get_contract_metadata(implements).key
    _validate_config_model(config, role="coordinator_type", allow_refs=False, allow_slots=True)

    def decorator(target: T) -> T:
        if is_resource_type(target) or is_operation_type(target):
            raise TypeError(f"{target!r} already declares another Lumora execution role")
        spec = CoordinatorSpec(
            key=validated_key,
            implements=contract_key,
            tags=tuple(str(t) for t in tags),
            title=str(title or getattr(target, "__name__", validated_key)),
            description=description or (getattr(target, "__doc__", None) or "").strip(),
        )
        setattr(target, _COORDINATOR_SPEC_ATTR, spec)
        setattr(target, "__lumora_config_model__", config)
        setattr(target, "__lumora_implemented_contract__", implements)
        return target

    return decorator
