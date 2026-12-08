"""Pure declarative named-environment specifications for Programs (DP1, C9)."""

import re
from enum import StrEnum
from typing import Annotated, Literal

from pydantic import Field, model_validator

from lumora.sdk.keys import SdkModel

_ENV_NAME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_-]{0,63}$")


def validate_environment_name(name: str) -> str:
    """Validate a Program-scoped named environment identifier (portable across Run Engine)."""
    if not isinstance(name, str) or "\x00" in name:
        raise ValueError("Environment name must be a non-empty string without null bytes")
    trimmed = name.strip()
    if trimmed != name or not _ENV_NAME_RE.match(trimmed):
        raise ValueError(
            f"Invalid environment name {name!r}: must start with a letter and contain "
            "1..64 ASCII letters, digits, '_' or '-'"
        )
    return trimmed


class NamedEnvironmentKind(StrEnum):
    """Ownership model for a Program-declared named environment."""

    OWNED = "owned"
    IMPORTED = "imported"


class OwnedEnvironmentSpec(SdkModel):
    """Named environment owned by this Program and backed by an approved execution profile."""

    kind: Literal["owned"] = "owned"
    profile: str = Field(min_length=1, max_length=128)
    description: str = Field(default="", max_length=512)

    @model_validator(mode="after")
    def _validate_profile(self) -> OwnedEnvironmentSpec:
        if not self.profile.strip() or self.profile != self.profile.strip():
            raise ValueError("OwnedEnvironmentSpec.profile must be a non-empty trimmed name")
        return self


class ImportedEnvironmentSpec(SdkModel):
    """Named environment borrowed from a parent Program via ProgramBinding.environment_imports."""

    kind: Literal["imported"] = "imported"
    description: str = Field(default="", max_length=512)


type NamedEnvironmentSpec = Annotated[
    OwnedEnvironmentSpec | ImportedEnvironmentSpec,
    Field(discriminator="kind"),
]
