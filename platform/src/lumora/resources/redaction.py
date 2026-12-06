"""Secret value collection and recursive text/JSON redaction for v4 Resources (DP3)."""

import dataclasses
import re
from collections.abc import Iterable, Mapping
from typing import Any

from pydantic import BaseModel, JsonValue, SecretStr

REDACTED_PLACEHOLDER = "[redacted]"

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
_NON_SECRET_KEY_SUFFIXES = (
    "_url",
    "_uri",
    "_endpoint",
    "_path",
    "_count",
    "_limit",
    "_ttl",
    "_seconds",
    "_ms",
    "_id",
    "_ids",
)

_CREDENTIAL_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"(?i)\b(bearer|basic)\s+[A-Za-z0-9._~+/=-]{6,}"),
    re.compile(r"\bsk-[A-Za-z0-9_-]{8,}\b"),
    re.compile(r"\bAIza[0-9A-Za-z_-]{16,}\b"),
)


def looks_like_secret_key(key: str) -> bool:
    """Return True when a config key name heuristically names a secret string value."""
    low = key.lower()
    if low.endswith(_NON_SECRET_KEY_SUFFIXES):
        return False
    return any(m in low for m in _SENSITIVE_FIELD_MARKERS)


def collect_secret_strings(obj: Any) -> tuple[str, ...]:
    """Recursively collect every declared or sensitive secret string from a model/structure."""
    found: list[str] = []

    def walk(value: Any, *, inherited_secret: bool = False) -> None:
        if isinstance(value, SecretStr):
            if raw := value.get_secret_value():
                found.append(raw)
        elif isinstance(value, str):
            if inherited_secret and value and value != REDACTED_PLACEHOLDER:
                found.append(value)
        elif isinstance(value, BaseModel):
            for fname, finfo in type(value).model_fields.items():
                extra = finfo.json_schema_extra
                marked = isinstance(extra, Mapping) and bool(extra.get("secret"))
                walk(
                    getattr(value, fname, None),
                    inherited_secret=inherited_secret or marked or looks_like_secret_key(fname),
                )
        elif dataclasses.is_dataclass(value) and not isinstance(value, type):
            for f in dataclasses.fields(value):
                walk(
                    getattr(value, f.name),
                    inherited_secret=inherited_secret or looks_like_secret_key(f.name),
                )
        elif isinstance(value, Mapping):
            for k, v in value.items():
                walk(v, inherited_secret=inherited_secret or looks_like_secret_key(str(k)))
        elif isinstance(value, (list, tuple, set, frozenset)):
            for item in value:
                walk(item, inherited_secret=inherited_secret)

    walk(obj)
    return tuple(sorted(set(found), key=len, reverse=True))


def redact_text(text: str, secret_values: Iterable[str]) -> str:
    """Redact all known secret values (longest-first) and common credential token patterns."""
    redacted = text
    for secret in sorted({s for s in secret_values if s}, key=len, reverse=True):
        redacted = redacted.replace(secret, REDACTED_PLACEHOLDER)
    for pattern in _CREDENTIAL_PATTERNS:
        redacted = pattern.sub(REDACTED_PLACEHOLDER, redacted)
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
