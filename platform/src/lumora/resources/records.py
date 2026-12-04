"""Pure v4 SavedResource models, secret sealing, narrow ResourceStore port, and Ref extraction."""

import asyncio
import copy
import dataclasses
import json
import re
import secrets
from collections.abc import AsyncIterator, Iterable, Mapping
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import Enum
from typing import Any, Protocol
from uuid import UUID, uuid4

from pydantic import BaseModel, Field, JsonValue, SecretStr, ValidationError, model_validator

from lumora.catalog import RefFieldDescriptor
from lumora.sdk import Ref, Scope, SdkModel, validate_versioned_key

SECRET_PLACEHOLDER = "[redacted]"

_SENSITIVE_FIELD_MARKERS = (
    "secret",
    "token",
    "password",
    "api_key",
    "apikey",
    "private_key",
    "credential",
    "authorization",
)

_CREDENTIAL_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"(?i)\b(bearer|basic)\s+[A-Za-z0-9._~+/=-]{6,}"),
    re.compile(r"\bsk-[A-Za-z0-9_-]{8,}\b"),
    re.compile(r"\bAIza[0-9A-Za-z_-]{16,}\b"),
)


class ResourceDagError(Exception):
    """Base error for v4 Resource storage, DAG validation, construction, and probing."""


class ResourceNotFoundError(ResourceDagError):
    """Raised when a referenced Resource UUID does not exist."""


class ResourceAccessError(ResourceDagError):
    """Raised when a caller attempts to access or link another owner's Resource."""


class ResourcePortMismatchError(ResourceDagError):
    """Raised when a target Resource does not provide the required @port."""


class CyclicResourceError(ResourceDagError):
    """Raised when a Ref[Port] dependency graph contains a cycle."""


class ResourceVersionConflictError(ResourceDagError):
    """Raised on optimistic concurrency version mismatch during update/delete."""


class ResourceInUseError(ResourceDagError):
    """Raised when deleting a Resource still referenced by other saved Resources."""


class ResourceValidationError(ResourceDagError):
    """Raised when a Resource config fails schema or Ref validation."""


class ResourceProbeUnsupportedError(ResourceDagError):
    """Raised when probing a Resource type that does not implement .probe()."""


class DestinationDeniedError(ResourceDagError):
    """Raised when a network egress destination violates operator confinement policy."""


class SecretCipher(Protocol):
    """Narrow symmetric cipher port for sealing persisted Resource secrets."""

    def encrypt(self, plaintext: str) -> str: ...

    def decrypt(self, ciphertext: str) -> str: ...


class EphemeralSecretCipher:
    """Zero-dependency in-memory opaque-token SecretCipher for unit tests and ephemeral stores."""

    def __init__(self) -> None:
        self._tokens: dict[str, str] = {}

    def encrypt(self, plaintext: str) -> str:
        token = f"v4sec:{secrets.token_urlsafe(24)}"
        self._tokens[token] = plaintext
        return token

    def decrypt(self, ciphertext: str) -> str:
        if ciphertext not in self._tokens:
            raise ResourceValidationError("Sealed secret token is invalid or unrecognized")
        return self._tokens[ciphertext]


def format_validation_error(type_key: str, exc: ValidationError) -> str:
    """Format Pydantic ValidationError using ONLY safe field locations and codes."""
    parts: list[str] = []
    for err in exc.errors(include_url=False, include_context=False, include_input=False):
        code = str(err.get("type", "validation_error"))
        raw_loc = tuple(err.get("loc", ()))
        if code == "extra_forbidden" and raw_loc:
            # Never echo caller-supplied unknown key names back in diagnostics.
            parent = ".".join(str(segment) for segment in raw_loc[:-1])
            loc = f"{parent}.<unknown_field>" if parent else "<unknown_field>"
        else:
            loc = ".".join(str(segment) for segment in raw_loc) or "<root>"
        parts.append(f"{loc} [{code}]")
    summary = "; ".join(parts) if parts else "schema validation failed"
    return f"Invalid config for {type_key!r}: {summary}"


def _escape_pointer_token(token: str) -> str:
    return token.replace("~", "~0").replace("/", "~1")


def _unescape_pointer_token(token: str) -> str:
    return token.replace("~1", "/").replace("~0", "~")


def _parse_pointer(pointer: str) -> list[str]:
    if not pointer.startswith("/"):
        raise ValueError(f"Invalid secret pointer {pointer!r}")
    return [_unescape_pointer_token(part) for part in pointer[1:].split("/")]


def _wire_field_key(field_name: str, field_info: Any) -> str:
    """Return canonical validation wire key matching model_json_schema(mode='validation')."""
    if isinstance(field_info.validation_alias, str) and field_info.validation_alias:
        return field_info.validation_alias
    if isinstance(field_info.alias, str) and field_info.alias:
        return field_info.alias
    return field_name


def _to_wire_value(
    value: Any,
    *,
    pointer_tokens: tuple[str, ...],
    cipher: SecretCipher | None,
    sealed_secrets: dict[str, str] | None,
) -> JsonValue:
    if isinstance(value, SecretStr):
        if cipher is not None and sealed_secrets is not None:
            pointer = "/" + "/".join(_escape_pointer_token(t) for t in pointer_tokens)
            sealed_secrets[pointer] = cipher.encrypt(value.get_secret_value())
        return SECRET_PLACEHOLDER
    if isinstance(value, Ref):
        return str(value.resource_id)
    if isinstance(value, UUID):
        return str(value)
    if isinstance(value, Enum):
        return _to_wire_value(
            value.value,
            pointer_tokens=pointer_tokens,
            cipher=cipher,
            sealed_secrets=sealed_secrets,
        )
    if isinstance(value, BaseModel):
        out: dict[str, JsonValue] = {}
        for field_name, field_info in type(value).model_fields.items():
            wire_key = _wire_field_key(field_name, field_info)
            field_val = getattr(value, field_name)
            out[wire_key] = _to_wire_value(
                field_val,
                pointer_tokens=(*pointer_tokens, wire_key),
                cipher=cipher,
                sealed_secrets=sealed_secrets,
            )
        return out
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        out_dc: dict[str, JsonValue] = {}
        for f in dataclasses.fields(value):
            out_dc[f.name] = _to_wire_value(
                getattr(value, f.name),
                pointer_tokens=(*pointer_tokens, f.name),
                cipher=cipher,
                sealed_secrets=sealed_secrets,
            )
        return out_dc
    if isinstance(value, Mapping):
        out_map: dict[str, JsonValue] = {}
        for k, v in value.items():
            key_str = str(k)
            out_map[key_str] = _to_wire_value(
                v,
                pointer_tokens=(*pointer_tokens, key_str),
                cipher=cipher,
                sealed_secrets=sealed_secrets,
            )
        return out_map
    if isinstance(value, (list, tuple)):
        return [
            _to_wire_value(
                item,
                pointer_tokens=(*pointer_tokens, str(idx)),
                cipher=cipher,
                sealed_secrets=sealed_secrets,
            )
            for idx, item in enumerate(value)
        ]
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    return str(value)


def model_to_wire_dict(model: BaseModel) -> dict[str, JsonValue]:
    """Return canonical validation-wire JSON dict with secrets masked (retains zero plaintext)."""
    wire = _to_wire_value(model, pointer_tokens=(), cipher=None, sealed_secrets=None)
    assert isinstance(wire, dict)
    return wire


def seal_config_model(
    model: BaseModel,
    cipher: SecretCipher,
) -> tuple[dict[str, JsonValue], dict[str, str]]:
    """Serialize a validated config model to canonical wire JSON with sealed secrets."""
    sealed: dict[str, str] = {}
    wire = _to_wire_value(model, pointer_tokens=(), cipher=cipher, sealed_secrets=sealed)
    assert isinstance(wire, dict)
    return wire, sealed


def assert_no_placeholder_secrets(model: BaseModel) -> None:
    """Reject literal '[redacted]' submitted as a SecretStr value."""

    def walk(value: Any, path: str) -> None:
        if isinstance(value, SecretStr):
            if value.get_secret_value().strip() == SECRET_PLACEHOLDER:
                raise ResourceValidationError(
                    f"Secret field at {path or '<root>'} cannot be set to literal placeholder"
                )
            return
        if isinstance(value, BaseModel):
            for fname, finfo in type(value).model_fields.items():
                key = _wire_field_key(fname, finfo)
                walk(getattr(value, fname), f"{path}.{key}" if path else key)
            return
        if dataclasses.is_dataclass(value) and not isinstance(value, type):
            for f in dataclasses.fields(value):
                walk(getattr(value, f.name), f"{path}.{f.name}" if path else f.name)
            return
        if isinstance(value, Mapping):
            for k, v in value.items():
                walk(v, f"{path}.{k}" if path else str(k))
            return
        if isinstance(value, (list, tuple)):
            for idx, item in enumerate(value):
                walk(item, f"{path}[{idx}]")

    walk(model, "")


def restore_unchanged_secrets(
    incoming: Mapping[str, JsonValue],
    existing_sealed: Mapping[str, str],
    cipher: SecretCipher,
) -> dict[str, JsonValue]:
    """Restore existing sealed secrets when update echoes '[redacted]' at an unchanged pointer."""
    restored: Any = copy.deepcopy(dict(incoming))
    for pointer, ciphertext in existing_sealed.items():
        tokens = _parse_pointer(pointer)
        target = restored
        matched = True
        for token in tokens[:-1]:
            if isinstance(target, list) and token.isdigit() and int(token) < len(target):
                target = target[int(token)]
            elif isinstance(target, dict) and token in target:
                target = target[token]
            else:
                matched = False
                break
        if not matched:
            continue
        last = tokens[-1]
        if isinstance(target, list) and last.isdigit() and int(last) < len(target):
            if target[int(last)] == SECRET_PLACEHOLDER:
                target[int(last)] = cipher.decrypt(ciphertext)
        elif isinstance(target, dict) and last in target:
            if target[last] == SECRET_PLACEHOLDER:
                target[last] = cipher.decrypt(ciphertext)
    return restored


def _resolve_local_schema_ref(
    node: Mapping[str, Any],
    root_schema: Mapping[str, Any],
) -> Mapping[str, Any]:
    ref = node.get("$ref")
    if not isinstance(ref, str) or not ref.startswith("#/"):
        return node
    current: Any = root_schema
    for part in ref[2:].split("/"):
        unescaped = _unescape_pointer_token(part)
        if isinstance(current, Mapping) and unescaped in current:
            current = current[unescaped]
        else:
            return node
    return current if isinstance(current, Mapping) else node


def _collect_schema_branches(
    schema_node: Mapping[str, Any] | None,
    root_schema: Mapping[str, Any],
) -> list[Mapping[str, Any]]:
    """Expand local $ref and allOf/anyOf/oneOf branches into all applicable schema nodes."""
    if schema_node is None:
        return []
    out: list[Mapping[str, Any]] = []
    seen_ids: set[int] = set()

    def expand(node: Mapping[str, Any]) -> None:
        resolved = _resolve_local_schema_ref(node, root_schema)
        if id(resolved) in seen_ids:
            return
        seen_ids.add(id(resolved))
        out.append(resolved)
        for kw in ("allOf", "anyOf", "oneOf"):
            branches = resolved.get(kw)
            if isinstance(branches, list):
                for branch in branches:
                    if isinstance(branch, Mapping):
                        expand(branch)

    expand(schema_node)
    return out


def _schema_marks_secret(schema_node: Mapping[str, Any], root_schema: Mapping[str, Any]) -> bool:
    for resolved in _collect_schema_branches(schema_node, root_schema):
        if (
            resolved.get("format") == "password"
            or bool(resolved.get("writeOnly"))
            or bool(resolved.get("secret"))
            or bool(resolved.get("x-lumora-secret"))
        ):
            return True
    return False


def _child_property_schemas(
    branches: list[Mapping[str, Any]],
    key: str,
) -> list[Mapping[str, Any]]:
    children: list[Mapping[str, Any]] = []
    for branch in branches:
        props = branch.get("properties")
        if isinstance(props, Mapping) and isinstance(props.get(key), Mapping):
            children.append(props[key])
        addl = branch.get("additionalProperties")
        if isinstance(addl, Mapping):
            children.append(addl)
    return children


def _child_item_schemas(branches: list[Mapping[str, Any]]) -> list[Mapping[str, Any]]:
    children: list[Mapping[str, Any]] = []
    for branch in branches:
        items_schema = branch.get("items")
        if isinstance(items_schema, Mapping):
            children.append(items_schema)
    return children


def seal_tier2_config(
    config: Mapping[str, JsonValue],
    schema: Mapping[str, Any],
    cipher: SecretCipher,
) -> tuple[dict[str, JsonValue], dict[str, str]]:
    """Seal schema-declared password/writeOnly/secret fields in a Tier-2 JSON config."""
    sealed: dict[str, str] = {}

    def walk(
        value: JsonValue,
        nodes: list[Mapping[str, Any]],
        pointer_tokens: tuple[str, ...],
        *,
        inherited_secret: bool = False,
    ) -> JsonValue:
        branches: list[Mapping[str, Any]] = []
        for node in nodes:
            branches.extend(_collect_schema_branches(node, schema))
        is_secret = inherited_secret or any(
            _schema_marks_secret(branch, schema) for branch in branches
        )
        if isinstance(value, (str, int, float, bool)):
            if is_secret:
                if isinstance(value, str) and value.strip() == SECRET_PLACEHOLDER:
                    raise ResourceValidationError(
                        "Tier-2 secret field cannot be set to literal placeholder"
                    )
                pointer = "/" + "/".join(_escape_pointer_token(t) for t in pointer_tokens)
                raw_text = value if isinstance(value, str) else json.dumps(value)
                sealed[pointer] = cipher.encrypt(raw_text)
                return SECRET_PLACEHOLDER
            return value
        if isinstance(value, dict):
            out: dict[str, JsonValue] = {}
            for k, v in value.items():
                child_nodes = _child_property_schemas(branches, k)
                key_sensitive = any(m in k.lower() for m in _SENSITIVE_FIELD_MARKERS)
                out[k] = walk(
                    v,
                    child_nodes,
                    (*pointer_tokens, k),
                    inherited_secret=is_secret or key_sensitive,
                )
            return out
        if isinstance(value, list):
            item_nodes = _child_item_schemas(branches)
            return [
                walk(
                    item,
                    item_nodes,
                    (*pointer_tokens, str(idx)),
                    inherited_secret=is_secret,
                )
                for idx, item in enumerate(value)
            ]
        return value

    wire = walk(copy.deepcopy(dict(config)), [schema], ())
    assert isinstance(wire, dict)
    return wire, sealed


def rehydrate_config(
    config: Mapping[str, JsonValue],
    sealed_secrets: Mapping[str, str],
    cipher: SecretCipher,
) -> tuple[dict[str, JsonValue], tuple[str, ...]]:
    """Unseal encrypted secrets into a transient config copy and return all secret values."""
    hydrated: Any = copy.deepcopy(dict(config))
    unsealed_values: list[str] = []
    for pointer, ciphertext in sealed_secrets.items():
        plaintext = cipher.decrypt(ciphertext)
        if plaintext:
            unsealed_values.append(plaintext)
        tokens = _parse_pointer(pointer)
        target = hydrated
        for token in tokens[:-1]:
            if isinstance(target, list):
                target = target[int(token)]
            elif isinstance(target, dict):
                target = target[token]
            else:
                raise ResourceValidationError(
                    f"Secret pointer {pointer!r} does not match config shape"
                )
        last = tokens[-1]
        if isinstance(target, list):
            target[int(last)] = plaintext
        elif isinstance(target, dict):
            target[last] = plaintext
        else:
            raise ResourceValidationError(f"Secret pointer {pointer!r} does not match config shape")
    return hydrated, tuple(unsealed_values)


def collect_secret_strings(obj: Any) -> tuple[str, ...]:
    """Recursively collect every declared or sensitive secret string from a model/structure."""
    secrets: list[str] = []

    def walk(value: Any, *, inherited_secret: bool = False) -> None:
        if isinstance(value, SecretStr):
            raw = value.get_secret_value()
            if raw:
                secrets.append(raw)
            return
        if isinstance(value, str):
            if inherited_secret and value and value != SECRET_PLACEHOLDER:
                secrets.append(value)
            return
        if isinstance(value, BaseModel):
            for field_name, field_info in type(value).model_fields.items():
                field_val = getattr(value, field_name, None)
                extra = field_info.json_schema_extra
                marked = isinstance(extra, Mapping) and bool(extra.get("secret"))
                looks_secret = any(m in field_name.lower() for m in _SENSITIVE_FIELD_MARKERS)
                walk(field_val, inherited_secret=inherited_secret or marked or looks_secret)
            return
        if dataclasses.is_dataclass(value) and not isinstance(value, type):
            for f in dataclasses.fields(value):
                looks_secret = any(m in f.name.lower() for m in _SENSITIVE_FIELD_MARKERS)
                walk(getattr(value, f.name), inherited_secret=inherited_secret or looks_secret)
            return
        if isinstance(value, Mapping):
            for k, v in value.items():
                key_sensitive = any(m in str(k).lower() for m in _SENSITIVE_FIELD_MARKERS)
                walk(v, inherited_secret=inherited_secret or key_sensitive)
            return
        if isinstance(value, (list, tuple, set, frozenset)):
            for item in value:
                walk(item, inherited_secret=inherited_secret)

    walk(obj)
    return tuple(sorted(set(secrets), key=len, reverse=True))


def redact_text(text: str, secrets: Iterable[str]) -> str:
    """Redact all known secret values (longest-first) and common credential token patterns."""
    redacted = text
    ordered = sorted({s for s in secrets if s}, key=len, reverse=True)
    for secret in ordered:
        redacted = redacted.replace(secret, SECRET_PLACEHOLDER)
    for pattern in _CREDENTIAL_PATTERNS:
        redacted = pattern.sub(SECRET_PLACEHOLDER, redacted)
    return redacted


def redact_json(value: JsonValue, secrets: Iterable[str]) -> JsonValue:
    """Recursively redact BOTH keys and values in structured JSON payloads."""
    ordered = tuple(sorted({s for s in secrets if s}, key=len, reverse=True))
    if isinstance(value, str):
        return redact_text(value, ordered)
    if isinstance(value, list):
        return [redact_json(item, ordered) for item in value]
    if isinstance(value, dict):
        return {redact_text(str(k), ordered): redact_json(v, ordered) for k, v in value.items()}
    return value


class ResourcePublicView(SdkModel):
    """Sanitized public API view of a SavedResource (zero sealed_secrets or raw SecretStr)."""

    resource_id: UUID
    type_key: str
    name: str
    owner_id: str
    config: dict[str, JsonValue] = Field(default_factory=dict)
    has_secrets: bool = False
    version: int = Field(default=1, ge=1)
    created_at: datetime
    updated_at: datetime


class SavedResource(SdkModel):
    """Internal persisted v4 Resource record keyed solely by UUID (zero ResourceCategory)."""

    resource_id: UUID = Field(default_factory=uuid4)
    type_key: str
    name: str
    owner_id: str
    config: dict[str, JsonValue] = Field(default_factory=dict)
    sealed_secrets: dict[str, str] = Field(default_factory=dict)
    version: int = Field(default=1, ge=1)
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    updated_at: datetime = Field(default_factory=lambda: datetime.now(UTC))

    @model_validator(mode="after")
    def _validate_record(self) -> SavedResource:
        validate_versioned_key(self.type_key, kind="resource_type")
        if not self.name.strip():
            raise ValueError("SavedResource.name must be non-empty")
        if not self.owner_id.strip():
            raise ValueError("SavedResource.owner_id must be non-empty")
        return self

    def to_public_view(self) -> ResourcePublicView:
        """Return a deep-copied public view with zero sealed_secrets."""
        return ResourcePublicView(
            resource_id=self.resource_id,
            type_key=self.type_key,
            name=self.name,
            owner_id=self.owner_id,
            config=copy.deepcopy(self.config),
            has_secrets=bool(self.sealed_secrets),
            version=self.version,
            created_at=self.created_at,
            updated_at=self.updated_at,
        )


@dataclass(frozen=True)
class RefEdge:
    """Resolved concrete Ref[Port] edge extracted from a Resource or Operation config."""

    field_path: str
    concrete_path: str
    target_id: UUID
    required_port: str
    scope: Scope


def _parse_ref_uuid(raw: object, *, concrete_path: str) -> UUID:
    if isinstance(raw, UUID):
        return raw
    if isinstance(raw, str):
        if raw.startswith("$ref:"):
            raise ResourceValidationError(
                f"Legacy '$ref:' string at {concrete_path!r} is forbidden in v4"
            )
        try:
            return UUID(raw)
        except ValueError as exc:
            raise ResourceValidationError(f"Invalid Resource UUID at {concrete_path!r}") from exc
    raise ResourceValidationError(
        f"Expected Resource UUID at {concrete_path!r}, got {type(raw).__name__}"
    )


def _walk_segments(
    current: object,
    segments: tuple[str, ...],
    *,
    concrete_path: str,
    field: RefFieldDescriptor,
    out: list[RefEdge],
) -> None:
    if current is None:
        return
    if not segments:
        target_id = _parse_ref_uuid(current, concrete_path=concrete_path)
        out.append(
            RefEdge(
                field_path=field.path,
                concrete_path=concrete_path,
                target_id=target_id,
                required_port=field.port_key,
                scope=field.scope,
            )
        )
        return

    head, tail = segments[0], segments[1:]
    if head == "[]":
        if not isinstance(current, (list, tuple)):
            raise ResourceValidationError(
                f"Expected array at {concrete_path!r}, got {type(current).__name__}"
            )
        for idx, item in enumerate(current):
            _walk_segments(
                item,
                tail,
                concrete_path=f"{concrete_path}[{idx}]",
                field=field,
                out=out,
            )
        return

    if head.startswith("[") and head.endswith("]"):
        idx = int(head[1:-1])
        if not isinstance(current, (list, tuple)):
            raise ResourceValidationError(
                f"Expected tuple/array at {concrete_path!r}, got {type(current).__name__}"
            )
        if idx < len(current):
            _walk_segments(
                current[idx],
                tail,
                concrete_path=f"{concrete_path}[{idx}]",
                field=field,
                out=out,
            )
        return

    if head == "*":
        if not isinstance(current, Mapping):
            raise ResourceValidationError(
                f"Expected mapping at {concrete_path!r}, got {type(current).__name__}"
            )
        for map_key, map_val in current.items():
            next_path = f"{concrete_path}.{map_key}" if concrete_path else str(map_key)
            _walk_segments(
                map_val,
                tail,
                concrete_path=next_path,
                field=field,
                out=out,
            )
        return

    if not isinstance(current, Mapping):
        raise ResourceValidationError(
            f"Expected object at {concrete_path!r}, got {type(current).__name__}"
        )
    if head not in current:
        return
    next_path = f"{concrete_path}.{head}" if concrete_path else head
    _walk_segments(
        current[head],
        tail,
        concrete_path=next_path,
        field=field,
        out=out,
    )


def extract_ref_edges(
    config: Mapping[str, JsonValue],
    ref_fields: tuple[RefFieldDescriptor, ...],
) -> tuple[RefEdge, ...]:
    """Extract every concrete Ref[Port] edge from a canonical wire config document."""
    edges: list[RefEdge] = []
    for field in ref_fields:
        segments = field.segments or tuple(part for part in field.path.split(".") if part)
        _walk_segments(config, segments, concrete_path="", field=field, out=edges)
    return tuple(edges)


class ResourceStore(Protocol):
    """Narrow storage port for saved v4 Resources with owner-scoped graph atomicity."""

    def owner_transaction(self, owner_id: str) -> AbstractAsyncContextManager[None]: ...

    async def create(self, resource: SavedResource) -> None: ...

    async def get(self, resource_id: UUID) -> SavedResource | None: ...

    async def update(self, expected_version: int, updated: SavedResource) -> bool: ...

    async def delete(
        self,
        resource_id: UUID,
        *,
        expected_version: int | None = None,
    ) -> bool: ...

    async def list_for_owner(
        self,
        owner_id: str,
        *,
        type_keys: frozenset[str] | None = None,
        offset: int = 0,
        limit: int = 50,
    ) -> tuple[tuple[SavedResource, ...], int]: ...

    async def list_all_for_owner(self, owner_id: str) -> tuple[SavedResource, ...]: ...


class InMemoryResourceStore:
    """Async-safe in-memory ResourceStore with owner-scoped atomic graph transactions."""

    def __init__(self) -> None:
        self._lock = asyncio.Lock()
        self._owner_locks: dict[str, asyncio.Lock] = {}
        self._records: dict[UUID, SavedResource] = {}

    @asynccontextmanager
    async def owner_transaction(self, owner_id: str) -> AsyncIterator[None]:
        owner_lock = self._owner_locks.setdefault(owner_id, asyncio.Lock())
        async with owner_lock:
            yield

    async def create(self, resource: SavedResource) -> None:
        async with self._lock:
            if resource.resource_id in self._records:
                raise ResourceVersionConflictError(
                    f"Resource {resource.resource_id} already exists"
                )
            self._records[resource.resource_id] = resource.model_copy(deep=True)

    async def get(self, resource_id: UUID) -> SavedResource | None:
        async with self._lock:
            rec = self._records.get(resource_id)
            return rec.model_copy(deep=True) if rec is not None else None

    async def update(self, expected_version: int, updated: SavedResource) -> bool:
        async with self._lock:
            current = self._records.get(updated.resource_id)
            if current is None or current.version != expected_version:
                return False
            self._records[updated.resource_id] = updated.model_copy(deep=True)
            return True

    async def delete(
        self,
        resource_id: UUID,
        *,
        expected_version: int | None = None,
    ) -> bool:
        async with self._lock:
            current = self._records.get(resource_id)
            if current is None:
                return False
            if expected_version is not None and current.version != expected_version:
                return False
            del self._records[resource_id]
            return True

    async def list_for_owner(
        self,
        owner_id: str,
        *,
        type_keys: frozenset[str] | None = None,
        offset: int = 0,
        limit: int = 50,
    ) -> tuple[tuple[SavedResource, ...], int]:
        async with self._lock:
            matching = [
                rec.model_copy(deep=True)
                for rec in self._records.values()
                if rec.owner_id == owner_id and (type_keys is None or rec.type_key in type_keys)
            ]
            matching.sort(key=lambda r: (r.created_at, str(r.resource_id)))
            total = len(matching)
            page = tuple(matching[offset : offset + limit])
            return page, total

    async def list_all_for_owner(self, owner_id: str) -> tuple[SavedResource, ...]:
        async with self._lock:
            return tuple(
                rec.model_copy(deep=True)
                for rec in self._records.values()
                if rec.owner_id == owner_id
            )
