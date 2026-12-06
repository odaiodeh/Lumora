"""Secret cipher port and config sealing/rehydration for v4 Resources (DP3)."""

import copy
import dataclasses
import json
import secrets
from collections.abc import Mapping
from enum import Enum
from typing import Any, Protocol
from uuid import UUID

from pydantic import BaseModel, JsonValue, SecretStr

from lumora.resources.errors import ResourceValidationError
from lumora.resources.redaction import REDACTED_PLACEHOLDER, looks_like_secret_key
from lumora.sdk import Ref

_TYPED_SECRET_PREFIX = "\x00lumora-json:"


def _encode_sealed_scalar(value: str | int | float | bool) -> str:
    return value if isinstance(value, str) else f"{_TYPED_SECRET_PREFIX}{json.dumps(value)}"


def _decode_sealed_scalar(ciphertext: str, cipher: SecretCipher) -> tuple[JsonValue, str]:
    plaintext = cipher.decrypt(ciphertext)
    if plaintext.startswith(_TYPED_SECRET_PREFIX):
        raw_json = plaintext[len(_TYPED_SECRET_PREFIX) :]
        try:
            decoded: JsonValue = json.loads(raw_json)
        except json.JSONDecodeError as exc:
            raise ResourceValidationError("Sealed typed secret payload is corrupted") from exc
        return decoded, raw_json
    return plaintext, plaintext


def _step_pointer_parent(
    root: Any,
    pointer: str,
    *,
    strict: bool,
) -> tuple[Any, str] | None:
    tokens = _parse_pointer(pointer)
    target = root
    for token in tokens[:-1]:
        if isinstance(target, list) and token.isdigit() and int(token) < len(target):
            target = target[int(token)]
        elif isinstance(target, dict) and token in target:
            target = target[token]
        else:
            if strict:
                raise ResourceValidationError(
                    f"Secret pointer {pointer!r} does not match config shape"
                )
            return None
    return target, tokens[-1]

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
        return REDACTED_PLACEHOLDER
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
            if value.get_secret_value().strip() == REDACTED_PLACEHOLDER:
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
        located = _step_pointer_parent(restored, pointer, strict=False)
        if located is None:
            continue
        target, last = located
        if isinstance(target, list) and last.isdigit() and int(last) < len(target):
            if target[int(last)] == REDACTED_PLACEHOLDER:
                target[int(last)], _ = _decode_sealed_scalar(ciphertext, cipher)
        elif isinstance(target, dict) and last in target and target[last] == REDACTED_PLACEHOLDER:
            target[last], _ = _decode_sealed_scalar(ciphertext, cipher)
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
    """Seal schema-declared secret fields (and heuristic secret strings) in a Tier-2 config."""
    sealed: dict[str, str] = {}

    def walk(
        value: JsonValue,
        nodes: list[Mapping[str, Any]],
        pointer_tokens: tuple[str, ...],
        *,
        schema_secret: bool = False,
        heuristic_secret: bool = False,
    ) -> JsonValue:
        branches = [b for node in nodes for b in _collect_schema_branches(node, schema)]
        is_schema_secret = schema_secret or any(_schema_marks_secret(b, schema) for b in branches)
        if isinstance(value, (str, int, float, bool)):
            should_seal = is_schema_secret or (heuristic_secret and isinstance(value, str))
            if not should_seal:
                return value
            if isinstance(value, str) and value.strip() == REDACTED_PLACEHOLDER:
                raise ResourceValidationError(
                    "Tier-2 secret field cannot be set to literal placeholder"
                )
            pointer = "/" + "/".join(_escape_pointer_token(t) for t in pointer_tokens)
            sealed[pointer] = cipher.encrypt(_encode_sealed_scalar(value))
            return REDACTED_PLACEHOLDER
        if isinstance(value, dict):
            return {
                k: walk(
                    v,
                    _child_property_schemas(branches, k),
                    (*pointer_tokens, k),
                    schema_secret=is_schema_secret,
                    heuristic_secret=heuristic_secret or looks_like_secret_key(k),
                )
                for k, v in value.items()
            }
        if isinstance(value, list):
            item_nodes = _child_item_schemas(branches)
            return [
                walk(
                    item,
                    item_nodes,
                    (*pointer_tokens, str(idx)),
                    schema_secret=is_schema_secret,
                    heuristic_secret=heuristic_secret,
                )
                for idx, item in enumerate(value)
            ]
        return value

    wire = walk(copy.deepcopy(dict(config)), [schema], ())
    if not isinstance(wire, dict):
        raise ResourceValidationError("Tier-2 config must be a JSON object")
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
        decoded, redaction_str = _decode_sealed_scalar(ciphertext, cipher)
        if redaction_str:
            unsealed_values.append(redaction_str)
        located = _step_pointer_parent(hydrated, pointer, strict=True)
        if located is None:
            raise ResourceValidationError(f"Secret pointer {pointer!r} does not match config shape")
        target, last = located
        if isinstance(target, list) and last.isdigit() and int(last) < len(target):
            target[int(last)] = decoded
        elif isinstance(target, dict) and last in target:
            target[last] = decoded
        else:
            raise ResourceValidationError(f"Secret pointer {pointer!r} does not match config shape")
    return hydrated, tuple(unsealed_values)
