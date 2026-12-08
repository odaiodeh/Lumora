"""100% non-secret RevisionManifest lockfile and DriftReport models (DP6, K-08)."""

import hashlib
import json
from collections.abc import Mapping, Sequence
from enum import StrEnum
from typing import Literal
from uuid import UUID

from pydantic import Field, JsonValue

from lumora.sdk import Effects, Mediation, NamedEnvironmentSpec, SdkModel

GRAPH_COORDINATOR_KEY = "lumora.graph@1"


class PinnedResourceRef(SdkModel):
    """Non-secret resource version pin stored inside RevisionManifest (zero secret values)."""

    resource_id: UUID
    type_key: str = Field(min_length=1)
    version: int = Field(ge=1)
    provides: tuple[str, ...] = ()


class PinnedOperationBinding(SdkModel):
    """Pinned Operation binding + evaluated ShapeRule snapshot at Publish time."""

    slot_path: str = Field(min_length=1)
    operation_key: str = Field(min_length=1)
    effective_contract: str = Field(min_length=1)
    input_schema: dict[str, JsonValue] = Field(default_factory=dict)
    output_schema: dict[str, JsonValue] = Field(default_factory=dict)
    effects: Effects
    mediation: Mediation
    supports_reconcile: bool = False
    adapter_key: str | None = None
    required_host_ports: tuple[str, ...] = ()
    placement_profile: str | None = None
    environment: str | None = None
    resource_refs: tuple[UUID, ...] = ()


class PinnedProgramBinding(SdkModel):
    """Pinned child Program@rev or owned inline coordinator binding at Publish time."""

    slot_path: str = Field(min_length=1)
    program_id: UUID | None = None
    revision: int | None = Field(default=None, ge=1)
    content_digest: str | None = None
    inline_coordinator_key: str | None = None
    inline_config_schema: dict[str, JsonValue] = Field(default_factory=dict)
    inline_input_schema: dict[str, JsonValue] = Field(default_factory=dict)
    inline_output_schema: dict[str, JsonValue] = Field(default_factory=dict)
    adapter_key: str | None = None
    effective_contract: str = Field(min_length=1)
    environment_imports: dict[str, str] = Field(default_factory=dict)
    inline_environments: dict[str, NamedEnvironmentSpec] = Field(default_factory=dict)


class RevisionManifest(SdkModel):
    """100% non-secret immutable lockfile frozen at Publish time (K-08)."""

    schema_version: Literal["lumora.revision_manifest@1"] = "lumora.revision_manifest@1"
    program_id: UUID
    revision: int = Field(ge=1)
    owner_id: str = Field(min_length=1)
    name: str = Field(min_length=1)
    coordinator_key: str = Field(min_length=1)
    contract_key: str = Field(min_length=1)
    config_schema: dict[str, JsonValue] = Field(default_factory=dict)
    input_schema: dict[str, JsonValue] = Field(default_factory=dict)
    output_schema: dict[str, JsonValue] = Field(default_factory=dict)
    operation_bindings: tuple[PinnedOperationBinding, ...] = ()
    program_bindings: tuple[PinnedProgramBinding, ...] = ()
    resource_closure: tuple[PinnedResourceRef, ...] = ()
    environments: dict[str, NamedEnvironmentSpec] = Field(default_factory=dict)
    content_digest: str = Field(pattern=r"^[a-f0-9]{64}$")


class DriftKind(StrEnum):
    """Classified drift between a frozen RevisionManifest and live platform state."""

    COORDINATOR_REMOVED = "coordinator_removed"
    OPERATION_REMOVED = "operation_removed"
    SHAPE_CHANGED = "shape_changed"
    RESOURCE_MISSING = "resource_missing"
    RESOURCE_VERSION_DRIFT = "resource_version_drift"
    CHILD_PROGRAM_REVISION_AVAILABLE = "child_program_revision_available"


class DriftItem(SdkModel):
    """Single actionable drift entry surfaced as a UI drift badge."""

    kind: DriftKind
    target: str = Field(min_length=1)
    pinned: str = ""
    current: str = ""
    severity: Literal["breaking", "advisory"] = "advisory"


class DriftReport(SdkModel):
    """Full drift inspection report for a published Program@rev (K-08)."""

    program_id: UUID
    revision: int = Field(ge=1)
    has_drift: bool
    has_breaking_drift: bool
    items: tuple[DriftItem, ...] = ()


def compute_manifest_digest(payload: dict[str, JsonValue]) -> str:
    """Compute deterministic SHA-256 digest over canonical semantic manifest content."""
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _dump_op_for_digest(binding: PinnedOperationBinding) -> dict[str, JsonValue]:
    data = binding.model_dump(mode="json")
    if binding.environment is None:
        data.pop("environment", None)
    return data


def _dump_prog_for_digest(binding: PinnedProgramBinding) -> dict[str, JsonValue]:
    data = binding.model_dump(mode="json")
    if not binding.environment_imports:
        data.pop("environment_imports", None)
    if not binding.inline_environments:
        data.pop("inline_environments", None)
    return data


def compute_revision_content_digest(
    *,
    coordinator_key: str,
    contract_key: str,
    config: Mapping[str, JsonValue],
    operation_bindings: Sequence[PinnedOperationBinding],
    program_bindings: Sequence[PinnedProgramBinding],
    resource_closure: Sequence[PinnedResourceRef],
    environments: Mapping[str, NamedEnvironmentSpec] | None = None,
) -> str:
    """Canonical SHA-256 semantic digest shared by Publish (DP6) and Admission (DP7)."""
    semantic_config = strip_visual_layout(coordinator_key, dict(config))
    digest_input: dict[str, JsonValue] = {
        "coordinator_key": coordinator_key,
        "contract_key": contract_key,
        "semantic_config": semantic_config,
        "operation_bindings": [_dump_op_for_digest(b) for b in operation_bindings],
        "program_bindings": [_dump_prog_for_digest(b) for b in program_bindings],
        "resource_closure": [r.model_dump(mode="json") for r in resource_closure],
    }
    if environments:
        digest_input["environments"] = {
            name: spec.model_dump(mode="json") for name, spec in sorted(environments.items())
        }
    return compute_manifest_digest(digest_input)


def _strip_nested_layouts(node: JsonValue) -> JsonValue:
    if isinstance(node, list):
        return [_strip_nested_layouts(item) for item in node]
    if isinstance(node, dict):
        if (
            node.get("kind") == "program"
            and node.get("inline_coordinator_key") == GRAPH_COORDINATOR_KEY
            and isinstance(node.get("inline_config"), dict)
        ):
            copy = dict(node)
            copy["inline_config"] = strip_visual_layout(
                GRAPH_COORDINATOR_KEY, copy["inline_config"]
            )
            return copy
        return {k: _strip_nested_layouts(v) for k, v in node.items()}
    return node


def strip_visual_layout(
    coordinator_key: str,
    config: dict[str, JsonValue],
) -> dict[str, JsonValue]:
    """Recursively strip visual canvas layout metadata before hashing semantic identity."""
    out: dict[str, JsonValue] = {}
    for k, v in config.items():
        if coordinator_key == GRAPH_COORDINATOR_KEY and k == "layout":
            continue
        out[k] = _strip_nested_layouts(v)
    return out
