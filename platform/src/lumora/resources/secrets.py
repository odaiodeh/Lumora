"""Secret cipher port, config sealing/rehydration, and redaction for v4 Resources (DP3)."""

import copy
import dataclasses
import json
import re
import secrets
from collections.abc import Iterable, Mapping
from enum import Enum
from typing import Any, Protocol
from uuid import UUID

from pydantic import BaseModel, JsonValue, SecretStr

from lumora.resources.errors import ResourceValidationError
from lumora.sdk import Ref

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
        return {
            (key := _wire_field_key(fname, finfo)): _to_wire_value(
                getattr(value, fname),
                pointer_tokens=(*pointer_tokens, key),
                cipher=cipher,
                sealed_secrets=sealed_secrets,
            )
            for fname, finfo in type(value).model_fields.items()
        }
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return {
            f.name: _to_wire_value(
                getattr(value, f.name),
                pointer_tokens=(*pointer_tokens, f.name),
                cipher=cipher,
                sealed_secrets=sealed_secrets,
            )
            for f in dataclasses.fields(value)
        }
    if isinstance(value, Mapping):
        return {
            str(k): _to_wire_value(
                v,
                pointer_tokens=(*pointer_tokens, str(k)),
                cipher=cipher,
                sealed_secrets=sealed_secrets,
            )
            for k, v in value.items()
        }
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
        elif dataclasses.is_dataclass(value) and not isinstance(value, type):
            for f in dataclasses.fields(value):
                walk(getattr(value, f.name), f"{path}.{f.name}" if path else f.name)
        elif isinstance(value, Mapping):
            for k, v in value.items():
                walk(v, f"{path}.{k}" if path else str(k))
        elif isinstance(value, (list, tuple)):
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
        for token in tokens[:-1]:
            if isinstance(target, list) and token.isdigit() and int(token) < len(target):
                target = target[int(token)]
            elif isinstance(target, dict) and token in target:
                target = target[token]
            else:
                target = None
                break
        if target is None:
            continue
        last = tokens[-1]
        if isinstance(target, list) and last.isdigit() and int(last) < len(target):
            if target[int(last)] == SECRET_PLACEHOLDER:
                target[int(last)] = cipher.decrypt(ciphertext)
        elif isinstance(target, dict) and last in target and target[last] == SECRET_PLACEHOLDER:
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
    return any(
        resolved.get("format") == "password"
        or bool(resolved.get("writeOnly"))
        or bool(resolved.get("secret"))
        or bool(resolved.get("x-lumora-secret"))
        for resolved in _collect_schema_branches(schema_node, root_schema)
    )


def _child_property_schemas(branches: list[Mapping[str, Any]], key: str) -> list[Mapping[str, Any]]:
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
    return [
        items_schema
        for branch in branches
        if isinstance((items_schema := branch.get("items")), Mapping)
    ]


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
        branches = [b for node in nodes for b in _collect_schema_branches(node, schema)]
        is_secret = inherited_secret or any(_schema_marks_secret(b, schema) for b in branches)
        if isinstance(value, (str, int, float, bool)):
            if not is_secret:
                return value
            if isinstance(value, str) and value.strip() == SECRET_PLACEHOLDER:
                raise ResourceValidationError(
                    "Tier-2 secret field cannot be set to literal placeholder"
                )
            pointer = "/" + "/".join(_escape_pointer_token(t) for t in pointer_tokens)
            raw_text = value if isinstance(value, str) else json.dumps(value)
            sealed[pointer] = cipher.encrypt(raw_text)
            return SECRET_PLACEHOLDER
        if isinstance(value, dict):
            return {
                k: walk(
                    v,
                    _child_property_schemas(branches, k),
                    (*pointer_tokens, k),
                    inherited_secret=is_secret
                    or any(m in k.lower() for m in _SENSITIVE_FIELD_MARKERS),
                )
                for k, v in value.items()
            }
        if isinstance(value, list):
            item_nodes = _child_item_schemas(branches)
            return [
                walk(item, item_nodes, (*pointer_tokens, str(idx)), inherited_secret=is_secret)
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
    found: list[str] = []

    def walk(value: Any, *, inherited_secret: bool = False) -> None:
        if isinstance(value, SecretStr):
            if raw := value.get_secret_value():
                found.append(raw)
        elif isinstance(value, str):
            if inherited_secret and value and value != SECRET_PLACEHOLDER:
                found.append(value)
        elif isinstance(value, BaseModel):
            for fname, finfo in type(value).model_fields.items():
                extra = finfo.json_schema_extra
                marked = isinstance(extra, Mapping) and bool(extra.get("secret"))
                looks_secret = any(m in fname.lower() for m in _SENSITIVE_FIELD_MARKERS)
                walk(
                    getattr(value, fname, None),
                    inherited_secret=inherited_secret or marked or looks_secret,
                )
        elif dataclasses.is_dataclass(value) and not isinstance(value, type):
            for f in dataclasses.fields(value):
                looks_secret = any(m in f.name.lower() for m in _SENSITIVE_FIELD_MARKERS)
                walk(getattr(value, f.name), inherited_secret=inherited_secret or looks_secret)
        elif isinstance(value, Mapping):
            for k, v in value.items():
                looks_secret = any(m in str(k).lower() for m in _SENSITIVE_FIELD_MARKERS)
                walk(v, inherited_secret=inherited_secret or looks_secret)
        elif isinstance(value, (list, tuple, set, frozenset)):
            for item in value:
                walk(item, inherited_secret=inherited_secret)

    walk(obj)
    return tuple(sorted(set(found), key=len, reverse=True))


def redact_text(text: str, secret_values: Iterable[str]) -> str:
    """Redact all known secret values (longest-first) and common credential token patterns."""
    redacted = text
    for secret in sorted({s for s in secret_values if s}, key=len, reverse=True):
        redacted = redacted.replace(secret, SECRET_PLACEHOLDER)
    for pattern in _CREDENTIAL_PATTERNS:
        redacted = pattern.sub(SECRET_PLACEHOLDER, redacted)
    return redacted


def redact_json(value: JsonValue, secret_values: Iterable[str]) -> JsonValue:
    """Recursively redact BOTH keys and values in structured JSON payloads."""
    ordered = tuple(sorted({s for s in secret_values if s}, key=len, reverse=True))
    if isinstance(value, str):
        return redact_text(value, ordered)
    if isinstance(value, list):
        return [redact_json(item, ordered) for item in value]
    if isinstance(value, dict):
        return {redact_text(str(k), ordered): redact_json(v, ordered) for k, v in value.items()}
    return value
