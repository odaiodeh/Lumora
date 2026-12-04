"""Declarative ShapeRule evaluation engine (K-04 — zero Control-Plane plugin callbacks)."""

from collections.abc import Callable, Mapping

from jsonschema import Draft202012Validator
from jsonschema.exceptions import SchemaError
from pydantic import JsonValue

from lumora.catalog.descriptors import ContractDescriptor, OperationDescriptor
from lumora.catalog.errors import ShapeRuleError
from lumora.sdk import ConditionOp, ConfigCondition, EffectiveShape

_MISSING = object()


def _lookup_path(data: Mapping[str, JsonValue], path: str) -> object:
    current: object = data
    for segment in path.split("."):
        if not isinstance(current, Mapping) or segment not in current:
            return _MISSING
        current = current[segment]
    return current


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
    try:
        Draft202012Validator.check_schema(schema_dict)
    except SchemaError as exc:
        raise ShapeRuleError(
            f"Operation {operation_key!r} ShapeRule field {field_path!r} "
            f"contains invalid JSON Schema: {exc.message}"
        ) from exc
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
        effective_contract_key = operation.implements[0]
        host_ports: list[str] = list(operation.host_ports)
        required_slots: dict[str, str] = {}
        matched_indices: list[int] = []
        input_override: dict[str, JsonValue] | None = None
        output_override: dict[str, JsonValue] | None = None

        declared_contracts = set(operation.implements)
        for idx, rule in enumerate(operation.shape_rules):
            if not all(_matches_condition(config, cond) for cond in rule.when):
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
                raw_in = _lookup_path(config, rule.input_schema_field)
                if raw_in is not _MISSING and raw_in is not None:
                    input_override = _validate_dynamic_schema(
                        raw_in,
                        field_path=rule.input_schema_field,
                        operation_key=operation.key,
                    )
            if rule.output_schema_field is not None:
                raw_out = _lookup_path(config, rule.output_schema_field)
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
