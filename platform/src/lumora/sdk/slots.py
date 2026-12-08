"""Durable Slot[Contract], ProgramSlot[Contract], and CallBinding connectors (K-02, K-07)."""

from dataclasses import dataclass
from enum import StrEnum
from types import GenericAlias, UnionType
from typing import Annotated, Any, ClassVar, Literal, TypeVar, Union, get_origin
from uuid import UUID

from pydantic import (
    Field,
    GetCoreSchemaHandler,
    GetJsonSchemaHandler,
    JsonValue,
    TypeAdapter,
    model_validator,
)
from pydantic.json_schema import JsonSchemaValue
from pydantic_core import CoreSchema, core_schema

from lumora.sdk.contracts import (
    Contract,
    StreamDelivery,
    contract_refines,
    get_contract_metadata,
    is_contract,
)
from lumora.sdk.effects import Effects, Mediation
from lumora.sdk.environments import validate_environment_name
from lumora.sdk.keys import SdkModel, validate_identifier, validate_versioned_key


class ApprovalPolicy(StrEnum):
    """Per-binding approval policy for an OperationBinding."""

    NONE = "none"
    REQUIRED = "required"
    ON_UNSAFE = "on_unsafe"

    def requires_approval(self, effects: Effects) -> bool:
        """Return True when this policy requires explicit approval for an effect class."""
        if self is ApprovalPolicy.REQUIRED:
            return True
        if self is ApprovalPolicy.ON_UNSAFE:
            return effects is not Effects.PURE
        return False


class RetryPolicy(SdkModel):
    """Operation-only retry policy bounded by K-10 RE-10 dispatch-phase rules."""

    max_attempts: int = Field(default=1, ge=1, le=20)
    initial_backoff_seconds: float = Field(default=1.0, gt=0)
    max_backoff_seconds: float = Field(default=60.0, gt=0)
    backoff_coefficient: float = Field(default=2.0, ge=1.0)

    @model_validator(mode="after")
    def _validate_backoff_bounds(self) -> RetryPolicy:
        if self.max_backoff_seconds < self.initial_backoff_seconds:
            raise ValueError("max_backoff_seconds must be >= initial_backoff_seconds")
        return self


@dataclass(frozen=True)
class SlotRequires:
    """Declarative capability requirements attached to a Slot[C] or ProgramSlot[C] (K-07)."""

    effects_in: tuple[Effects, ...] | None = None
    mediation_in: tuple[Mediation, ...] | None = None
    requires_stream: bool = False
    stream_deliveries: tuple[StreamDelivery, ...] = ()
    required_families: tuple[str, ...] = ()
    tags: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if self.effects_in is not None:
            object.__setattr__(self, "effects_in", tuple(Effects(e) for e in self.effects_in))
        if self.mediation_in is not None:
            object.__setattr__(self, "mediation_in", tuple(Mediation(m) for m in self.mediation_in))
        object.__setattr__(
            self,
            "stream_deliveries",
            tuple(StreamDelivery(d) for d in self.stream_deliveries),
        )
        object.__setattr__(
            self,
            "required_families",
            tuple(validate_identifier(f, kind="contract family") for f in self.required_families),
        )
        object.__setattr__(self, "tags", tuple(str(t) for t in self.tags))
        if self.stream_deliveries and not self.requires_stream:
            object.__setattr__(self, "requires_stream", True)

    def to_json_dict(self) -> dict[str, JsonValue]:
        out: dict[str, JsonValue] = {
            "requires_stream": self.requires_stream,
            "stream_deliveries": [d.value for d in self.stream_deliveries],
            "required_families": list(self.required_families),
            "tags": list(self.tags),
        }
        if self.effects_in is not None:
            out["effects_in"] = [e.value for e in self.effects_in]
        if self.mediation_in is not None:
            out["mediation_in"] = [m.value for m in self.mediation_in]
        return out

    @classmethod
    def from_json_dict(cls, raw: dict[str, Any]) -> SlotRequires:
        allowed = {
            "effects_in",
            "mediation_in",
            "requires_stream",
            "stream_deliveries",
            "required_families",
            "tags",
        }
        extra = set(raw) - allowed
        if extra:
            raise ValueError(f"Unknown SlotRequires fields: {sorted(extra)}")
        return cls(
            effects_in=tuple(Effects(e) for e in raw["effects_in"])
            if raw.get("effects_in") is not None
            else None,
            mediation_in=tuple(Mediation(m) for m in raw["mediation_in"])
            if raw.get("mediation_in") is not None
            else None,
            requires_stream=bool(raw.get("requires_stream", False)),
            stream_deliveries=tuple(StreamDelivery(d) for d in raw.get("stream_deliveries", ())),
            required_families=tuple(str(f) for f in raw.get("required_families", ())),
            tags=tuple(str(t) for t in raw.get("tags", ())),
        )

    def __get_pydantic_json_schema__(
        self,
        schema: CoreSchema,
        handler: GetJsonSchemaHandler,
    ) -> JsonSchemaValue:
        json_schema = dict(handler(schema))
        slot_meta = json_schema.get("x-lumora-slot")
        if isinstance(slot_meta, dict):
            json_schema["x-lumora-slot"] = {
                **slot_meta,
                "requires": self.to_json_dict(),
            }
        return json_schema


class OperationBinding(SdkModel):
    """Slot binding targeting a bounded Operation attempt (K-07)."""

    kind: Literal["operation"] = "operation"
    operation_key: str
    operation_id: UUID | None = None
    config: dict[str, JsonValue] = Field(default_factory=dict)
    placement_profile: str | None = None
    environment: str | None = None
    retry_policy: RetryPolicy = Field(default_factory=RetryPolicy)
    approval_policy: ApprovalPolicy = ApprovalPolicy.NONE

    @model_validator(mode="after")
    def _validate_operation_binding(self) -> OperationBinding:
        validate_versioned_key(self.operation_key, kind="operation")
        if self.placement_profile is not None and not self.placement_profile.strip():
            raise ValueError("placement_profile must be non-empty when set")
        if self.environment is not None:
            validate_environment_name(self.environment)
        return self


class ProgramBinding(SdkModel):
    """Slot binding targeting a pinned Program@rev or owned inline body (K-07 — no auto-retry)."""

    kind: Literal["program"] = "program"
    program_id: UUID | None = None
    revision: int | None = Field(default=None, ge=1)
    inline_coordinator_key: str | None = None
    inline_config: dict[str, JsonValue] | None = None
    environment_imports: dict[str, str] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _validate_program_binding(self) -> ProgramBinding:
        has_pinned = self.program_id is not None or self.revision is not None
        has_inline = self.inline_coordinator_key is not None or self.inline_config is not None
        if has_pinned and has_inline:
            raise ValueError(
                "ProgramBinding must specify either a pinned (program_id, revision) "
                "or an owned inline body (inline_coordinator_key, inline_config), not both"
            )
        if not has_pinned and not has_inline:
            raise ValueError(
                "ProgramBinding requires either (program_id, revision) or "
                "(inline_coordinator_key, inline_config)"
            )
        if has_pinned and (self.program_id is None or self.revision is None):
            raise ValueError("Pinned ProgramBinding requires both program_id and revision")
        if has_inline:
            if self.inline_coordinator_key is None or self.inline_config is None:
                raise ValueError(
                    "Inline ProgramBinding requires both inline_coordinator_key and inline_config"
                )
            validate_versioned_key(self.inline_coordinator_key, kind="coordinator")
        for target_name, source_name in self.environment_imports.items():
            validate_environment_name(target_name)
            validate_environment_name(source_name)
        return self


type CallBinding = Annotated[OperationBinding | ProgramBinding, Field(discriminator="kind")]

_CALL_BINDING_ADAPTER: TypeAdapter[OperationBinding | ProgramBinding] = TypeAdapter(
    Annotated[OperationBinding | ProgramBinding, Field(discriminator="kind")]
)
_PROGRAM_BINDING_ADAPTER: TypeAdapter[ProgramBinding] = TypeAdapter(ProgramBinding)

_BOUND_SLOT_CACHE: dict[tuple[type, bool], type[Slot[Any]]] = {}


class Slot[C: Contract[Any, Any, Any]]:
    """Durable call connector accepting any Operation or Program implementing Contract C (K-07)."""

    __slots__ = ("binding",)
    binding: OperationBinding | ProgramBinding
    _contract_type: ClassVar[type[Contract[Any, Any, Any]] | None] = None
    _contract_key: ClassVar[str | None] = None
    _program_only: ClassVar[bool] = False

    def __init__(self, binding: OperationBinding | ProgramBinding) -> None:
        if self._program_only and not isinstance(binding, ProgramBinding):
            raise TypeError(
                f"{type(self).__name__} only accepts ProgramBinding, got {type(binding).__name__}"
            )
        if not isinstance(binding, (OperationBinding, ProgramBinding)):
            raise TypeError(
                f"{type(self).__name__} expects OperationBinding or ProgramBinding, "
                f"got {type(binding).__name__}"
            )
        object.__setattr__(self, "binding", binding.model_copy(deep=True))

    def __setattr__(self, name: str, value: Any) -> None:
        raise AttributeError(f"{type(self).__name__} instances are immutable")

    def __delattr__(self, name: str) -> None:
        raise AttributeError(f"{type(self).__name__} instances are immutable")

    @property
    def contract_type(self) -> type[Contract[Any, Any, Any]] | None:
        return self._contract_type

    @property
    def contract_key(self) -> str | None:
        return self._contract_key

    @property
    def program_only(self) -> bool:
        return self._program_only

    def __repr__(self) -> str:
        label = self._contract_type.__name__ if self._contract_type is not None else "Any"
        kind_name = "ProgramSlot" if self._program_only else "Slot"
        return f"{kind_name}[{label}]({self.binding!r})"

    def __eq__(self, other: object) -> bool:
        if isinstance(other, Slot):
            return (
                self._program_only == other._program_only
                and self._contract_key == other._contract_key
                and self.binding == other.binding
            )
        return NotImplemented

    __hash__ = None  # type: ignore[assignment]

    def __class_getitem__(cls, item: Any) -> Any:
        if isinstance(item, TypeVar):
            return GenericAlias(cls, (item,))
        origin = get_origin(item)
        if origin in (Union, UnionType):
            raise TypeError(
                f"Union {cls.__name__}[{item!r}] is forbidden: bind exactly one @contract"
            )
        if not is_contract(item):
            raise TypeError(
                f"{cls.__name__}[C] requires a single @contract-decorated Contract, got {item!r}"
            )
        program_only = issubclass(cls, ProgramSlot)
        cache_key = (item, program_only)
        cached = _BOUND_SLOT_CACHE.get(cache_key)
        if cached is not None:
            return cached
        meta = get_contract_metadata(item)
        prefix = "ProgramSlot" if program_only else "Slot"
        bound = type(
            f"{prefix}[{item.__name__}]",
            (ProgramSlot if program_only else Slot,),
            {
                "__slots__": (),
                "__module__": cls.__module__,
                "_contract_type": item,
                "_contract_key": meta.key,
                "_program_only": program_only,
            },
        )
        _BOUND_SLOT_CACHE[cache_key] = bound
        return bound

    @classmethod
    def _validate(cls, value: Any) -> Slot[Any]:
        if cls._contract_type is None:
            raise TypeError(
                f"Unparameterized {cls.__name__} cannot be used as a field; "
                f"use {cls.__name__}[Contract]"
            )
        if isinstance(value, Slot):
            if cls._program_only and not isinstance(value.binding, ProgramBinding):
                raise ValueError("ProgramSlot only accepts ProgramBinding")
            if value._contract_type is not None and not contract_refines(
                value._contract_type, cls._contract_type
            ):
                raise ValueError(
                    f"Incompatible Slot contract {value._contract_key!r} for required "
                    f"contract {cls._contract_key!r}"
                )
            return cls(value.binding)
        binding: OperationBinding | ProgramBinding
        if cls._program_only:
            binding = _PROGRAM_BINDING_ADAPTER.validate_python(value)
        else:
            binding = _CALL_BINDING_ADAPTER.validate_python(value)
        return cls(binding)

    @classmethod
    def _wrap_binding(cls, binding: OperationBinding | ProgramBinding) -> Slot[Any]:
        return cls(binding)

    @classmethod
    def __get_pydantic_core_schema__(
        cls,
        source_type: Any,
        handler: GetCoreSchemaHandler,
    ) -> CoreSchema:
        if cls._contract_type is None:
            raise TypeError(
                f"Unparameterized {cls.__name__} cannot be used in Pydantic models; "
                f"use {cls.__name__}[Contract]"
            )
        binding_type: Any = (
            ProgramBinding
            if cls._program_only
            else Annotated[OperationBinding | ProgramBinding, Field(discriminator="kind")]
        )
        binding_core = handler.generate_schema(binding_type)
        from_binding = core_schema.no_info_after_validator_function(
            cls._wrap_binding,
            binding_core,
        )
        return core_schema.json_or_python_schema(
            json_schema=from_binding,
            python_schema=core_schema.no_info_plain_validator_function(cls._validate),
            serialization=core_schema.plain_serializer_function_ser_schema(
                lambda slot: slot.binding.model_dump(mode="json"),
                info_arg=False,
            ),
        )

    @classmethod
    def __get_pydantic_json_schema__(
        cls,
        schema: CoreSchema,
        handler: GetJsonSchemaHandler,
    ) -> JsonSchemaValue:
        if cls._contract_key is None:
            raise TypeError(f"Unparameterized {cls.__name__} has no contract key")
        base_schema = dict(handler(schema))
        base_schema["x-lumora-slot"] = {
            "contract": cls._contract_key,
            "kind": "program" if cls._program_only else "any",
        }
        return base_schema


class ProgramSlot[C: Contract[Any, Any, Any]](Slot[C]):
    """Durable call connector restricting binding strictly to Programs implementing C (K-07)."""

    __slots__ = ()
    _program_only: ClassVar[bool] = True
