"""Declarative ShapeRule evaluation engine (K-04 — zero Control-Plane plugin callbacks)."""

from collections.abc import Callable, Mapping

from jsonschema import Draft202012Validator
from jsonschema.exceptions import SchemaError
from pydantic import JsonValue
from referencing import Registry, Resource
from referencing.exceptions import Unresolvable
from referencing.jsonschema import DRAFT202012

from lumora.catalog.descriptors import ContractDescriptor, OperationDescriptor
from lumora.catalog.errors import ShapeRuleError
from lumora.sdk import ConditionOp, ConfigCondition, EffectiveShape

_MISSING = object()
_MAP_SCHEMA_KEYWORDS = (
    "properties",
    "$defs",
    "definitions",
    "dependentSchemas",
    "patternProperties",
)
_LIST_SCHEMA_KEYWORDS = ("allOf", "anyOf", "oneOf", "prefixItems")
_SINGLE_SCHEMA_KEYWORDS = (
    "items",
    "additionalProperties",
    "not",
    "if",
    "then",
    "else",
    "contains",
    "propertyNames",
    "unevaluatedProperties",
    "unevaluatedItems",
    "contentSchema",
)


def _lookup_path(data: Mapping[str, JsonValue], path: str) -> object:
    current: object = data
    for segment in path.split("."):
        if not isinstance(current, Mapping) or segment not in current:
            return _MISSING
        current = current[segment]
    return current


def _apply_schema_defaults(
    config: Mapping[str, JsonValue],
    config_schema: Mapping[str, JsonValue],
) -> dict[str, JsonValue]:
    merged: dict[str, JsonValue] = dict(config)
    props = config_schema.get("properties")
    if isinstance(props, Mapping):
        for prop_name, prop_schema in props.items():
            if (
                prop_name not in merged
                and isinstance(prop_schema, Mapping)
                and "default" in prop_schema
            ):
                merged[str(prop_name)] = prop_schema["default"]
    return merged


def _matches_condition(data: Mapping[str, JsonValue], cond: ConfigCondition) -> bool:
    actual = _lookup_path(data, cond.path)
    if cond.op is ConditionOp.EXISTS:
        return actual is not _MISSING and actual is not None
    if cond.op is ConditionOp.TRUTHY:
        return actual is not _MISSING and bool(actual)
    if cond.op is ConditionOp.FALSY:
        return actual is _MISSING or not bool(actual)
    if actual is _MISSING:
        return False
    if cond.op is ConditionOp.EQUALS:
        return actual == cond.value
    if cond.op is ConditionOp.NOT_EQUALS:
        return actual != cond.value
    if cond.op is ConditionOp.IN:
        return isinstance(cond.value, list) and actual in cond.value
    raise ShapeRuleError(f"Unsupported ConditionOp {cond.op!r}")


def validate_self_contained_schema(
    schema_dict: dict[str, JsonValue],
    *,
    error_label: str,
    error_cls: type[Exception],
) -> None:
    """Validate Draft 2020-12 JSON Schema with zero external $ref and verified local refs."""
    try:
        Draft202012Validator.check_schema(schema_dict)
        resource: Resource[JsonValue] = Resource.from_contents(
            schema_dict, default_specification=DRAFT202012
        )
        resolver = Registry[JsonValue]().with_resource("", resource).resolver()
        stack: list[object] = [schema_dict]
        seen: set[int] = set()
        while stack:
            current = stack.pop()
            if not isinstance(current, Mapping) or id(current) in seen:
                continue
            seen.add(id(current))
            for ref_key in ("$ref", "$dynamicRef"):
                if ref_key in current:
                    ref_val = current[ref_key]
                    if not isinstance(ref_val, str) or not ref_val.startswith("#"):
                        raise error_cls(f"{error_label} cannot contain external {ref_key} targets")
                    target = resolver.lookup(ref_val).contents
                    if not isinstance(target, (Mapping, bool)):
                        raise error_cls(f"{error_label} {ref_key} {ref_val!r} is not a schema")
                    stack.append(target)
            for key in _MAP_SCHEMA_KEYWORDS:
                child = current.get(key)
                if isinstance(child, Mapping):
                    stack.extend(child.values())
            for key in _LIST_SCHEMA_KEYWORDS:
                child = current.get(key)
                if isinstance(child, list):
                    stack.extend(child)
            for key in _SINGLE_SCHEMA_KEYWORDS:
                if key in current:
                    stack.append(current[key])
    except error_cls:
        raise
    except (SchemaError, Unresolvable, RecursionError) as exc:
        raise error_cls(f"{error_label} contains invalid JSON Schema: {exc}") from None


def _validate_dynamic_schema(
    raw: object,
    *,
    field_path: str,
    operation_key: str,
) -> dict[str, JsonValue]:
    if not isinstance(raw, Mapping):
        raise ShapeRuleError(
            f"Operation {operation_key!r} ShapeRule schema field {field_path!r} "
            f"must be a JSON Schema object, got {type(raw).__name__}"
        )
    schema_dict: dict[str, JsonValue] = dict(raw)
    validate_self_contained_schema(
        schema_dict,
        error_label=f"Operation {operation_key!r} ShapeRule field {field_path!r}",
        error_cls=ShapeRuleError,
    )
    return schema_dict


class ShapeRuleEngine:
    """Pure, deterministic evaluator of declarative ShapeRules for Tier-1 and Tier-2 ops."""

    def evaluate(
        self,
        operation: OperationDescriptor,
        config: Mapping[str, JsonValue],
        *,
        contract_lookup: Callable[[str], ContractDescriptor],
    ) -> EffectiveShape:
        effective_config = _apply_schema_defaults(config, operation.config_schema)
        effective_contract_key = operation.implements[0]
        host_ports: list[str] = list(operation.host_ports)
        required_slots: dict[str, str] = {}
        matched_indices: list[int] = []
        input_override: dict[str, JsonValue] | None = None
        output_override: dict[str, JsonValue] | None = None

        declared_contracts = set(operation.implements)
        for idx, rule in enumerate(operation.shape_rules):
            if not all(_matches_condition(effective_config, cond) for cond in rule.when):
                continue
            matched_indices.append(idx)
            if rule.contract is not None:
                if rule.contract not in declared_contracts:
                    raise ShapeRuleError(
                        f"ShapeRule[{idx}] on {operation.key!r} selected undeclared contract "
                        f"{rule.contract!r}"
                    )
                effective_contract_key = rule.contract
            for hp in rule.require_host_ports:
                if hp not in host_ports:
                    host_ports.append(hp)
            for slot_name, slot_contract in rule.require_slots.items():
                required_slots[slot_name] = slot_contract
            if rule.input_schema_field is not None:
                raw_in = _lookup_path(effective_config, rule.input_schema_field)
                if raw_in is not _MISSING and raw_in is not None:
                    input_override = _validate_dynamic_schema(
                        raw_in,
                        field_path=rule.input_schema_field,
                        operation_key=operation.key,
                    )
            if rule.output_schema_field is not None:
                raw_out = _lookup_path(effective_config, rule.output_schema_field)
                if raw_out is not _MISSING and raw_out is not None:
                    output_override = _validate_dynamic_schema(
                        raw_out,
                        field_path=rule.output_schema_field,
                        operation_key=operation.key,
                    )

        contract_desc = contract_lookup(effective_contract_key)
        return EffectiveShape(
            contract_key=effective_contract_key,
            input_schema=(
                input_override
                if input_override is not None
                else dict(contract_desc.metadata.input_schema)
            ),
            output_schema=(
                output_override
                if output_override is not None
                else dict(contract_desc.metadata.output_schema)
            ),
            event_schema=(
                dict(contract_desc.metadata.event_schema)
                if contract_desc.metadata.event_schema is not None
                else None
            ),
            required_host_ports=tuple(host_ports),
            required_slots=required_slots,
            matched_rule_indices=tuple(matched_indices),
        )
