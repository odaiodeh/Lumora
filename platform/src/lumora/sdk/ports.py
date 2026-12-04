"""Pure in-process @port and @host_port declarations (K-01 — zero policy flags)."""

from collections.abc import Callable
from enum import StrEnum
from typing import (
    Any,
    ParamSpec,
    ParamSpecArgs,
    ParamSpecKwargs,
    TypeVar,
    TypeVarTuple,
    get_args,
    get_protocol_members,
    get_type_hints,
    runtime_checkable,
)
from weakref import WeakKeyDictionary

from pydantic import model_validator

from lumora.sdk.keys import SdkModel, validate_identifier, validate_versioned_key


class HostLifetime(StrEnum):
    """Lifetime of a runtime-injected @host_port capability."""

    ATTEMPT = "attempt"
    WORKER = "worker"


class PortMetadata(SdkModel):
    """Pure interface metadata for a @port Protocol (zero security/policy flags)."""

    key: str
    group: str = "general"
    extends: tuple[str, ...] = ()
    title: str | None = None
    description: str = ""

    @model_validator(mode="after")
    def _validate_metadata(self) -> PortMetadata:
        validate_versioned_key(self.key, kind="port")
        validate_identifier(self.group, kind="port group")
        for base_key in self.extends:
            validate_versioned_key(base_key, kind="port")
            if base_key == self.key:
                raise ValueError(f"@port {self.key!r} cannot extend itself")
        return self


class HostPortMetadata(SdkModel):
    """Pure interface metadata for a @host_port Protocol (zero security/policy flags)."""

    key: str
    lifetime: HostLifetime = HostLifetime.ATTEMPT
    title: str | None = None
    description: str = ""

    @model_validator(mode="after")
    def _validate_metadata(self) -> HostPortMetadata:
        validate_versioned_key(self.key, kind="host_port")
        return self


# Keep metadata out of Protocol.__dict__ so typing.runtime_checkable isinstance() stays intact.
_PORT_REGISTRY: WeakKeyDictionary[type, PortMetadata] = WeakKeyDictionary()
_PORT_BASES: WeakKeyDictionary[type, tuple[type, ...]] = WeakKeyDictionary()
_HOST_PORT_REGISTRY: WeakKeyDictionary[type, HostPortMetadata] = WeakKeyDictionary()


_SYNTHETIC_PROTOCOL_ATTRS = frozenset(
    {
        "__subclasshook__",
        "__init_subclass__",
        "__class_getitem__",
        "_proto_hook",
    }
)


def _is_synthetic_typing_fn(fn: Any) -> bool:
    return getattr(fn, "__module__", None) == "typing"


def _contains_type_parameter(annotation: Any) -> bool:
    if isinstance(annotation, (TypeVar, ParamSpec, TypeVarTuple, ParamSpecArgs, ParamSpecKwargs)):
        return True
    if getattr(annotation, "__parameters__", ()):
        return True
    if isinstance(annotation, (list, tuple)):
        return any(_contains_type_parameter(item) for item in annotation)
    for arg in get_args(annotation):
        if _contains_type_parameter(arg):
            return True
    return False


def _unwrap_callable(member: Any) -> Any:
    if isinstance(member, (staticmethod, classmethod)):
        return member.__func__
    if isinstance(member, property):
        return member.fget
    return member


def _assert_protocol(cls: type, *, decorator_name: str) -> None:
    if not isinstance(cls, type) or not getattr(cls, "_is_protocol", False):
        raise TypeError(
            f"@{decorator_name} may only decorate a typing.Protocol subclass, got {cls!r}"
        )
    params = getattr(cls, "__parameters__", ()) or getattr(cls, "__type_params__", ())
    if params:
        raise TypeError(
            f"@{decorator_name} {cls.__name__} must be monomorphic "
            f"(unresolved type parameters: {params!r})"
        )
    for base in cls.__mro__:
        if base.__module__ in ("typing", "builtins"):
            continue
        for attr_name, raw_member in base.__dict__.items():
            if attr_name in _SYNTHETIC_PROTOCOL_ATTRS:
                continue
            fn = _unwrap_callable(raw_member)
            if not callable(fn) or _is_synthetic_typing_fn(fn):
                continue
            fn_type_params = getattr(fn, "__type_params__", ())
            if fn_type_params:
                raise TypeError(
                    f"@{decorator_name} {cls.__name__}.{attr_name} must be monomorphic "
                    f"(generic method type parameters: {fn_type_params!r})"
                )
            try:
                hints = get_type_hints(fn)
            except Exception:
                hints = getattr(fn, "__annotations__", {})
            for hint in hints.values():
                if _contains_type_parameter(hint):
                    raise TypeError(
                        f"@{decorator_name} {cls.__name__}.{attr_name} must be monomorphic "
                        f"(unresolved type variable in signature: {hint!r})"
                    )


def is_port(obj: object) -> bool:
    """Return True if ``obj`` is a @port-decorated Protocol class."""
    return isinstance(obj, type) and obj in _PORT_REGISTRY


def get_port_metadata(cls: type) -> PortMetadata:
    """Return frozen PortMetadata for a @port Protocol class."""
    meta = _PORT_REGISTRY.get(cls) if isinstance(cls, type) else None
    if meta is None:
        raise TypeError(f"{cls!r} is not a @port-decorated Protocol")
    return meta


def is_host_port(obj: object) -> bool:
    """Return True if ``obj`` is a @host_port-decorated Protocol class."""
    return isinstance(obj, type) and obj in _HOST_PORT_REGISTRY


def get_host_port_metadata(cls: type) -> HostPortMetadata:
    """Return frozen HostPortMetadata for a @host_port Protocol class."""
    meta = _HOST_PORT_REGISTRY.get(cls) if isinstance(cls, type) else None
    if meta is None:
        raise TypeError(f"{cls!r} is not a @host_port-decorated Protocol")
    return meta


def port_satisfies(provided: type, required: type) -> bool:
    """Return True if ``provided`` @port equals or nominally extends ``required`` @port."""
    if not is_port(provided) or not is_port(required):
        raise TypeError("port_satisfies requires @port-decorated Protocol classes")
    target_key = get_port_metadata(required).key
    visited: set[str] = set()
    stack: list[type] = [provided]
    while stack:
        current = stack.pop()
        meta = get_port_metadata(current)
        if meta.key == target_key:
            return True
        if meta.key in visited:
            continue
        visited.add(meta.key)
        stack.extend(_PORT_BASES.get(current, ()))
    return False


def port[T: type](
    key: str,
    *,
    group: str = "general",
    extends: type | tuple[type, ...] = (),
    title: str | None = None,
    description: str = "",
) -> Callable[[T], T]:
    """Declare a runtime-checkable monomorphic @port Protocol (K-01)."""
    validated_key = validate_versioned_key(key, kind="port")
    validated_group = validate_identifier(group, kind="port group")
    base_tuple = (extends,) if isinstance(extends, type) else tuple(extends)
    base_keys: list[str] = []
    for base in base_tuple:
        if not is_port(base):
            raise TypeError(f"@port extends= entry {base!r} must be a @port-decorated Protocol")
        base_key = get_port_metadata(base).key
        if base_key == validated_key:
            raise ValueError(f"@port {validated_key!r} cannot extend itself")
        if base_key in base_keys:
            raise ValueError(f"Duplicate extends= entry {base_key!r} on @port {validated_key!r}")
        base_keys.append(base_key)

    def decorator(cls: T) -> T:
        _assert_protocol(cls, decorator_name="port")
        if is_host_port(cls):
            raise TypeError(f"{cls.__name__} cannot be both @port and @host_port")
        if is_port(cls):
            for base in base_tuple:
                if port_satisfies(base, cls):
                    raise ValueError(f"Cyclic @port inheritance involving {validated_key!r}")
        cls_members = get_protocol_members(cls)
        for base in base_tuple:
            missing = get_protocol_members(base) - cls_members
            if missing:
                raise TypeError(
                    f"@port {validated_key!r} extends {get_port_metadata(base).key!r} "
                    f"but is missing required protocol member(s): {sorted(missing)!r}"
                )
        checked = runtime_checkable(cls)
        meta = PortMetadata(
            key=validated_key,
            group=validated_group,
            extends=tuple(base_keys),
            title=title or cls.__name__,
            description=description or (cls.__doc__ or "").strip(),
        )
        _PORT_REGISTRY[checked] = meta
        _PORT_BASES[checked] = base_tuple
        return checked

    return decorator


def host_port[T: type](
    key: str,
    *,
    lifetime: HostLifetime = HostLifetime.ATTEMPT,
    title: str | None = None,
    description: str = "",
) -> Callable[[T], T]:
    """Declare a runtime-injected @host_port Protocol (K-01)."""
    validated_key = validate_versioned_key(key, kind="host_port")
    if not isinstance(lifetime, HostLifetime):
        raise TypeError(f"lifetime must be HostLifetime, got {lifetime!r}")

    def decorator(cls: T) -> T:
        _assert_protocol(cls, decorator_name="host_port")
        if is_port(cls):
            raise TypeError(f"{cls.__name__} cannot be both @port and @host_port")
        checked = runtime_checkable(cls)
        meta = HostPortMetadata(
            key=validated_key,
            lifetime=lifetime,
            title=title or cls.__name__,
            description=description or (cls.__doc__ or "").strip(),
        )
        _HOST_PORT_REGISTRY[checked] = meta
        return checked

    return decorator
