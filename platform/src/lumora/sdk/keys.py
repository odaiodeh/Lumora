"""Canonical versioned keys, strict frozen SDK models, and JSON helpers."""

import re
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, JsonValue, StrictInt, TypeAdapter

VERSIONED_KEY_RE = re.compile(r"^[a-z][a-z0-9_]*(?:\.[a-z][a-z0-9_]*)*@[1-9][0-9]*$")
IDENTIFIER_RE = re.compile(r"^[a-z][a-z0-9_]*(?:[.-][a-z0-9_]+)*$")
SEMVER_RE = re.compile(r"^[0-9]+\.[0-9]+\.[0-9]+(?:[-+][0-9A-Za-z.-]+)?$")

_PORTABLE_JSON = TypeAdapter(JsonValue, config=ConfigDict(allow_inf_nan=False))

type NonNegStrictInt = Annotated[StrictInt, Field(ge=0)]


class SdkModel(BaseModel):
    """Strict, immutable value model shared across lumora.sdk declarations."""

    model_config = ConfigDict(extra="forbid", frozen=True)


def validate_versioned_key(key: str, *, kind: str) -> str:
    """Validate a versioned schema/type key such as ``lumora.graph@1``."""
    if not isinstance(key, str) or not VERSIONED_KEY_RE.fullmatch(key):
        raise ValueError(
            f"Invalid {kind} key {key!r}: expected lowercase dotted name with '@<version>' "
            "(for example 'openai.chat@1')"
        )
    return key


def parse_versioned_key(key: str) -> tuple[str, int]:
    """Split a validated versioned key into ``(name, major_version)``."""
    validate_versioned_key(key, kind="versioned")
    name, version_text = key.rsplit("@", 1)
    return name, int(version_text)


def validate_identifier(value: str, *, kind: str) -> str:
    """Validate an open discovery string (group, family, plugin key, or namespace)."""
    if not isinstance(value, str) or not IDENTIFIER_RE.fullmatch(value):
        raise ValueError(
            f"Invalid {kind} {value!r}: expected lowercase alphanumeric identifier "
            "(separators '.', '-', '_')"
        )
    return value


def validate_semver(value: str) -> str:
    """Validate a plugin release semantic version string."""
    if not isinstance(value, str) or not SEMVER_RE.fullmatch(value):
        raise ValueError(
            f"Invalid plugin version {value!r}: expected semantic version like '1.0.0'"
        )
    return value


def portable_json(value: object) -> JsonValue:
    """Validate that a value is strictly JSON-portable with finite numbers only."""
    return _PORTABLE_JSON.validate_python(value, strict=True)
