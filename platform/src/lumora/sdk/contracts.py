"""Pure JSON wire @contract declarations, StreamDelivery, and ContractAdapter (K-01)."""

from collections.abc import Callable, Mapping
from enum import StrEnum
from types import UnionType
from typing import Any, ClassVar, Generic, TypeVar, Union, get_args, get_origin

from pydantic import BaseModel, Field, JsonValue, TypeAdapter, model_validator

from lumora.sdk.keys import SdkModel, validate_identifier, validate_versioned_key

_CONTRACT_META_ATTR = "__lumora_contract__"
_CONTRACT_REFINES_ATTR = "__lumora_contract_refines__"


class StreamDelivery(StrEnum):
    """Delivery guarantee for typed live stream events on a @contract."""

    DELTA = "delta"
    LATEST = "latest"
    DURABLE = "durable"


class StreamEvent(SdkModel):
    """Optional base model for typed contract stream events declaring delivery mode."""

    delivery: ClassVar[StreamDelivery] = StreamDelivery.DURABLE


InputT = TypeVar("InputT", bound=BaseModel)
OutputT = TypeVar("OutputT", bound=BaseModel)
EventT = TypeVar("EventT", default=None)


class Contract(Generic[InputT, OutputT, EventT]):
    """Base declaration for a pure JSON wire interface Contract[I, O, E]."""

    input_model: ClassVar[type[BaseModel]]
    output_model: ClassVar[type[BaseModel]]
    event_model: ClassVar[Any] = None


class ContractMetadata(SdkModel):
    """Pure interface metadata for a @contract (zero security/policy flags)."""

    key: str
    family: str = "general"
    refines: str | None = None
    title: str | None = None
    description: str = ""
    input_schema: dict[str, JsonValue]
    output_schema: dict[str, JsonValue]
    event_schema: dict[str, JsonValue] | None = None
    stream_delivery: dict[str, StreamDelivery] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _validate_metadata(self) -> ContractMetadata:
        validate_versioned_key(self.key, kind="contract")
        validate_identifier(self.family, kind="contract family")
        if self.refines is not None:
            validate_versioned_key(self.refines, kind="contract")
            if self.refines == self.key:
                raise ValueError(f"@contract {self.key!r} cannot refine itself")
        return self


class ContractAdapter(SdkModel):
    """Pure-data declarative adapter bridging source_contract -> target_contract (K-01)."""

    key: str
    source_contract: str
    target_contract: str
    input_mapping: dict[str, str] = Field(default_factory=dict)
    output_mapping: dict[str, str] = Field(default_factory=dict)
    event_mapping: dict[str, str] = Field(default_factory=dict)
    description: str = ""

    @model_validator(mode="after")
    def _validate_keys(self) -> ContractAdapter:
        validate_versioned_key(self.key, kind="contract_adapter")
        validate_versioned_key(self.source_contract, kind="source_contract")
        validate_versioned_key(self.target_contract, kind="target_contract")
        if self.source_contract == self.target_contract:
            raise ValueError(
                f"ContractAdapter {self.key!r} must bridge two distinct contracts, "
                f"got {self.source_contract!r}"
            )
        for mapping_name, mapping in (
            ("input_mapping", self.input_mapping),
            ("output_mapping", self.output_mapping),
            ("event_mapping", self.event_mapping),
        ):
            validate_disjoint_mapping_targets(
                mapping, context=f"ContractAdapter {self.key!r} {mapping_name}"
            )
        return self


def check_mapping_targets(mapping: Mapping[str, str]) -> tuple[str, tuple[str, ...]] | None:
    """Return ('invalid', (path,)) or ('overlap', (path_a, path_b)) if targets are malformed."""
    parsed_paths: list[tuple[str, tuple[str, ...]]] = []
    for target_path in mapping:
        parts = tuple(target_path.split("."))
        if not parts or any(not p.strip() for p in parts):
            return ("invalid", (target_path,))
        parsed_paths.append((target_path, parts))
    parsed_paths.sort(key=lambda item: item[1])
    for idx in range(len(parsed_paths) - 1):
        path_a, parts_a = parsed_paths[idx]
        path_b, parts_b = parsed_paths[idx + 1]
        if len(parts_a) < len(parts_b) and parts_b[: len(parts_a)] == parts_a:
            return ("overlap", (path_a, path_b))
    return None


def validate_disjoint_mapping_targets(
    mapping: Mapping[str, str],
    *,
    context: str = "mapping",
) -> None:
    """Validate that dotted destination paths in a mapping are well-formed and non-overlapping."""
    err = check_mapping_targets(mapping)
    if err is None:
        return
    kind, paths = err
    if kind == "invalid":
        raise ValueError(f"{context} has invalid target path {paths[0]!r}")
    raise ValueError(f"{context} has overlapping destination paths {paths[0]!r} and {paths[1]!r}")


def is_contract(obj: object) -> bool:
    """Return True if ``obj`` is a @contract-decorated Contract subclass."""
    return (
        isinstance(obj, type) and issubclass(obj, Contract) and _CONTRACT_META_ATTR in obj.__dict__
    )


def get_contract_metadata(cls: type[Contract[Any, Any, Any]]) -> ContractMetadata:
    """Return frozen ContractMetadata for a @contract class."""
    meta = cls.__dict__.get(_CONTRACT_META_ATTR) if isinstance(cls, type) else None
    if not isinstance(meta, ContractMetadata):
        raise TypeError(f"{cls!r} is not a @contract-decorated Contract subclass")
    return meta


def contract_refines(
    provided: type[Contract[Any, Any, Any]],
    required: type[Contract[Any, Any, Any]],
) -> bool:
    """Return True if ``provided`` contract equals or nominally refines ``required``."""
    if not is_contract(provided) or not is_contract(required):
        raise TypeError("contract_refines requires @contract-decorated Contract classes")
    target_key = get_contract_metadata(required).key
    visited: set[str] = set()
    current: type[Contract[Any, Any, Any]] | None = provided
    while current is not None:
        meta = get_contract_metadata(current)
        if meta.key == target_key:
            return True
        if meta.key in visited:
            break
        visited.add(meta.key)
        current = current.__dict__.get(_CONTRACT_REFINES_ATTR)
    return False


def _extract_contract_type_args(cls: type) -> tuple[type[BaseModel], type[BaseModel], Any]:
    for base in getattr(cls, "__orig_bases__", ()):
        origin = get_origin(base)
        if origin is Contract:
            args = get_args(base)
            if len(args) < 2:
                raise TypeError(
                    f"@contract {cls.__name__} must parameterize Contract[InputModel, OutputModel] "
                    "or Contract[InputModel, OutputModel, EventModel]"
                )
            input_type = args[0]
            output_type = args[1]
            event_type = args[2] if len(args) >= 3 else None
            if event_type is type(None):
                event_type = None
            return input_type, output_type, event_type
    raise TypeError(
        f"@contract {cls.__name__} must directly subclass parameterized "
        "Contract[InputModel, OutputModel] or Contract[InputModel, OutputModel, EventModel]"
    )


def _validate_event_model(event_type: Any, *, contract_name: str) -> tuple[type[BaseModel], ...]:
    if event_type is None:
        return ()
    if isinstance(event_type, type) and issubclass(event_type, BaseModel):
        return (event_type,)
    origin = get_origin(event_type)
    if origin in (Union, UnionType):
        members = get_args(event_type)
        validated: list[type[BaseModel]] = []
        for member in members:
            if not (isinstance(member, type) and issubclass(member, BaseModel)):
                raise TypeError(
                    f"@contract {contract_name} stream event union member {member!r} "
                    "must be a Pydantic BaseModel subclass"
                )
            validated.append(member)
        return tuple(validated)
    raise TypeError(
        f"@contract {contract_name} event type {event_type!r} must be None, "
        "a Pydantic BaseModel subclass, or a Union of BaseModel subclasses"
    )


def _resolve_stream_delivery(
    event_models: tuple[type[BaseModel], ...],
    explicit: StreamDelivery | Mapping[str, StreamDelivery] | None,
    *,
    contract_key: str,
) -> dict[str, StreamDelivery]:
    if not event_models:
        if explicit is not None:
            raise ValueError(
                f"@contract {contract_key!r} declares stream_delivery without a stream event type E"
            )
        return {}
    if isinstance(explicit, StreamDelivery):
        return {model.__name__: explicit for model in event_models}
    if explicit is not None:
        result: dict[str, StreamDelivery] = {}
        for event_name, delivery in explicit.items():
            if not isinstance(delivery, StreamDelivery):
                raise TypeError(
                    f"@contract {contract_key!r} stream_delivery[{event_name!r}] "
                    f"must be StreamDelivery, got {delivery!r}"
                )
            result[str(event_name)] = delivery
        return result
    return {
        model.__name__: getattr(model, "delivery", StreamDelivery.DURABLE) for model in event_models
    }


def contract[T: type[Contract[Any, Any, Any]]](
    key: str,
    *,
    family: str = "general",
    refines: type[Contract[Any, Any, Any]] | None = None,
    stream_delivery: StreamDelivery | Mapping[str, StreamDelivery] | None = None,
    title: str | None = None,
    description: str = "",
) -> Callable[[T], T]:
    """Declare a pure JSON wire @contract (K-01 — zero security/policy flags)."""
    validated_key = validate_versioned_key(key, kind="contract")
    validated_family = validate_identifier(family, kind="contract family")
    refines_key: str | None = None
    if refines is not None:
        if not is_contract(refines):
            raise TypeError(
                f"@contract refines= target {refines!r} must be a @contract-decorated Contract"
            )
        refines_key = get_contract_metadata(refines).key
        if refines_key == validated_key:
            raise ValueError(f"@contract {validated_key!r} cannot refine itself")

    def decorator(cls: T) -> T:
        if not isinstance(cls, type) or not issubclass(cls, Contract):
            raise TypeError(f"@contract may only decorate a Contract subclass, got {cls!r}")
        input_type, output_type, event_type = _extract_contract_type_args(cls)
        if not (isinstance(input_type, type) and issubclass(input_type, BaseModel)):
            raise TypeError(
                f"@contract {cls.__name__} input type {input_type!r} must be a BaseModel subclass"
            )
        if not (isinstance(output_type, type) and issubclass(output_type, BaseModel)):
            raise TypeError(
                f"@contract {cls.__name__} output type {output_type!r} must be a BaseModel subclass"
            )
        event_models = _validate_event_model(event_type, contract_name=cls.__name__)
        deliveries = _resolve_stream_delivery(
            event_models, stream_delivery, contract_key=validated_key
        )
        input_schema: dict[str, JsonValue] = input_type.model_json_schema(mode="validation")
        output_schema: dict[str, JsonValue] = output_type.model_json_schema(mode="serialization")
        event_schema: dict[str, JsonValue] | None = (
            TypeAdapter(event_type).json_schema(mode="serialization")
            if event_type is not None
            else None
        )
        meta = ContractMetadata(
            key=validated_key,
            family=validated_family,
            refines=refines_key,
            title=title or cls.__name__,
            description=description or (cls.__doc__ or "").strip(),
            input_schema=input_schema,
            output_schema=output_schema,
            event_schema=event_schema,
            stream_delivery=deliveries,
        )
        cls.input_model = input_type
        cls.output_model = output_type
        cls.event_model = event_type
        setattr(cls, _CONTRACT_META_ATTR, meta)
        setattr(cls, _CONTRACT_REFINES_ATTR, refines)
        return cls

    return decorator
