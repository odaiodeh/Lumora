"""Monomorphic UUID Ref[Port] connector and DI Scope (K-02, K-03)."""

from enum import StrEnum
from types import GenericAlias, UnionType
from typing import Any, ClassVar, TypeVar, Union, get_origin
from uuid import UUID

from pydantic import GetCoreSchemaHandler, GetJsonSchemaHandler
from pydantic.json_schema import JsonSchemaValue
from pydantic_core import CoreSchema, core_schema

from lumora.sdk.ports import get_port_metadata, is_port, port_satisfies


class Scope(StrEnum):
    """Per-attempt DI sharing scope for a Ref[Port] dependency edge (K-03)."""

    ATTEMPT_SHARED = "attempt_shared"
    EDGE_ISOLATED = "edge_isolated"

    def __get_pydantic_json_schema__(
        self,
        schema: CoreSchema,
        handler: GetJsonSchemaHandler,
    ) -> JsonSchemaValue:
        json_schema = dict(handler(schema))
        ref_meta = json_schema.get("x-lumora-ref")
        if isinstance(ref_meta, dict):
            json_schema["x-lumora-ref"] = {**ref_meta, "scope": self.value}
        return json_schema


_BOUND_REF_CACHE: dict[type, type[Ref[Any]]] = {}


class Ref[P]:
    """Pure immutable Resource UUID bound to one monomorphic @port Protocol (K-02)."""

    __slots__ = ("resource_id",)
    resource_id: UUID
    _port_type: ClassVar[type | None] = None
    _port_key: ClassVar[str | None] = None

    def __init__(self, resource_id: UUID | str) -> None:
        if isinstance(resource_id, str):
            if resource_id.startswith("$ref:"):
                raise ValueError(
                    "Legacy '$ref:' strings are forbidden in v4; use a canonical Resource UUID"
                )
            parsed = UUID(resource_id)
        elif isinstance(resource_id, UUID):
            parsed = resource_id
        else:
            raise TypeError(f"Ref expects a UUID or UUID string, got {type(resource_id).__name__}")
        object.__setattr__(self, "resource_id", parsed)

    def __setattr__(self, name: str, value: Any) -> None:
        raise AttributeError("Ref instances are immutable")

    def __delattr__(self, name: str) -> None:
        raise AttributeError("Ref instances are immutable")

    @property
    def port_type(self) -> type | None:
        return self._port_type

    @property
    def port_key(self) -> str | None:
        return self._port_key

    def __str__(self) -> str:
        return str(self.resource_id)

    def __repr__(self) -> str:
        port_label = self._port_type.__name__ if self._port_type is not None else "Any"
        return f"Ref[{port_label}]({str(self.resource_id)!r})"

    def __eq__(self, other: object) -> bool:
        if isinstance(other, Ref):
            return self.resource_id == other.resource_id
        return NotImplemented

    def __hash__(self) -> int:
        return hash(self.resource_id)

    def __class_getitem__(cls, item: Any) -> Any:
        if isinstance(item, TypeVar):
            return GenericAlias(cls, (item,))
        origin = get_origin(item)
        if origin in (Union, UnionType):
            raise TypeError(
                f"Union Ref[{item!r}] is forbidden (K-02): Ref[P] must bind exactly one @port"
            )
        if not is_port(item):
            raise TypeError(f"Ref[P] requires a single @port-decorated Protocol, got {item!r}")
        cached = _BOUND_REF_CACHE.get(item)
        if cached is not None:
            return cached
        meta = get_port_metadata(item)
        bound = type(
            f"Ref[{item.__name__}]",
            (Ref,),
            {
                "__slots__": (),
                "__module__": cls.__module__,
                "_port_type": item,
                "_port_key": meta.key,
            },
        )
        _BOUND_REF_CACHE[item] = bound
        return bound

    @classmethod
    def _validate(cls, value: Any) -> Ref[Any]:
        if cls._port_type is None:
            raise TypeError("Unparameterized Ref cannot be used as a field; use Ref[Port]")
        if isinstance(value, Ref):
            if value._port_type is not None and not port_satisfies(
                value._port_type, cls._port_type
            ):
                raise ValueError(
                    f"Incompatible Ref port {value._port_key!r} for required port {cls._port_key!r}"
                )
            return cls(value.resource_id)
        if isinstance(value, (UUID, str)):
            return cls(value)
        raise ValueError(
            f"Ref[{cls._port_type.__name__}] expects a Resource UUID, got {type(value).__name__}"
        )

    @classmethod
    def __get_pydantic_core_schema__(
        cls,
        source_type: Any,
        handler: GetCoreSchemaHandler,
    ) -> CoreSchema:
        if cls._port_type is None:
            raise TypeError("Unparameterized Ref cannot be used in Pydantic models; use Ref[Port]")
        return core_schema.no_info_plain_validator_function(
            cls._validate,
            serialization=core_schema.plain_serializer_function_ser_schema(
                lambda ref: str(ref.resource_id),
                info_arg=False,
                return_schema=core_schema.str_schema(),
            ),
        )

    @classmethod
    def __get_pydantic_json_schema__(
        cls,
        schema: CoreSchema,
        handler: GetJsonSchemaHandler,
    ) -> JsonSchemaValue:
        if cls._port_key is None:
            raise TypeError("Unparameterized Ref has no port key")
        return {
            "type": "string",
            "format": "uuid",
            "x-lumora-ref": {
                "port": cls._port_key,
                "scope": Scope.ATTEMPT_SHARED.value,
            },
        }
