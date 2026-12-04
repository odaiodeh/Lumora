"""Declarative pure-data ShapeRule declarations (K-04 — zero Control-Plane callbacks)."""

from enum import StrEnum

from pydantic import Field, JsonValue, model_validator

from lumora.sdk.keys import SdkModel, validate_versioned_key


class ConditionOp(StrEnum):
    """Pure declarative predicates evaluated against an Operation config document."""

    EQUALS = "equals"
    NOT_EQUALS = "not_equals"
    IN = "in"
    EXISTS = "exists"
    TRUTHY = "truthy"
    FALSY = "falsy"


class ConfigCondition(SdkModel):
    """Single dotted-path predicate over Operation configuration."""

    path: str
    op: ConditionOp
    value: JsonValue = None

    @model_validator(mode="after")
    def _validate_condition(self) -> ConfigCondition:
        if not self.path or not all(part.strip() for part in self.path.split(".")):
            raise ValueError(f"Invalid config path {self.path!r} in ShapeRule condition")
        if self.op is ConditionOp.IN and not isinstance(self.value, list):
            raise ValueError("ConditionOp.IN requires a JSON list value")
        return self


class ShapeRule(SdkModel):
    """Pure-data rule inferring effective contract, host ports, and dynamic schemas (K-04)."""

    when: tuple[ConfigCondition, ...] = ()
    contract: str | None = None
    require_host_ports: tuple[str, ...] = ()
    input_schema_field: str | None = None
    output_schema_field: str | None = None
    require_slots: dict[str, str] = Field(default_factory=dict)
    description: str = ""

    @model_validator(mode="after")
    def _validate_rule(self) -> ShapeRule:
        if self.contract is not None:
            validate_versioned_key(self.contract, kind="contract")
        for host_port_key in self.require_host_ports:
            validate_versioned_key(host_port_key, kind="host_port")
        for slot_name, contract_key in self.require_slots.items():
            if not slot_name.strip():
                raise ValueError("ShapeRule require_slots keys must be non-empty")
            validate_versioned_key(contract_key, kind="contract")
        for field_path in (self.input_schema_field, self.output_schema_field):
            if field_path is not None and (
                not field_path or not all(part.strip() for part in field_path.split("."))
            ):
                raise ValueError(f"Invalid schema field path {field_path!r} in ShapeRule")
        return self


class EffectiveShape(SdkModel):
    """Deterministic result of evaluating an Operation's ShapeRules against a config."""

    contract_key: str
    input_schema: dict[str, JsonValue]
    output_schema: dict[str, JsonValue]
    event_schema: dict[str, JsonValue] | None = None
    required_host_ports: tuple[str, ...] = ()
    required_slots: dict[str, str] = Field(default_factory=dict)
    matched_rule_indices: tuple[int, ...] = ()
