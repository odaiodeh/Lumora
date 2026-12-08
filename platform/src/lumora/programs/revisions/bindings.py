"""Pure helpers walking Slot/CallBinding trees and schema-guided revision adoption (DP6)."""

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Annotated, Any, get_args, get_origin
from uuid import UUID

from pydantic import BaseModel, JsonValue

from lumora.catalog import Catalog
from lumora.sdk import (
    ApprovalPolicy,
    CallBinding,
    OperationBinding,
    ProgramBinding,
    Slot,
    SlotRequires,
)


@dataclass(frozen=True)
class DiscoveredBinding:
    """Single Slot/CallBinding discovered from a validated coordinator config model."""

    slot_path: str
    binding: CallBinding
    required_contract: str | None
    requires: SlotRequires | None


@dataclass(frozen=True)
class IndexedOperationSlot:
    """Authoritative operation binding extracted from a validated coordinator config model."""

    local_slot: str
    qualified_slot: str
    operation_key: str
    config: dict[str, JsonValue]
    approval_policy: ApprovalPolicy
    placement_profile: str | None
    environment: str | None


@dataclass(frozen=True)
class IndexedProgramSlot:
    """Authoritative child-program binding extracted from a validated coordinator config model."""

    local_slot: str
    qualified_slot: str
    program_id: UUID | None
    revision: int | None
    inline_coordinator_key: str | None
    inline_config: dict[str, JsonValue] | None
    environment_imports: dict[str, str]


@dataclass(frozen=True)
class VerifiedCoordinatorBindings:
    """Complete typed binding index for one coordinator body (including inline children)."""

    operations: dict[str, IndexedOperationSlot]
    programs: dict[str, IndexedProgramSlot]


def _extract_slot_requires(metadata: tuple[Any, ...] | list[Any]) -> SlotRequires | None:
    for item in metadata:
        if isinstance(item, SlotRequires):
            return item
    return None


def _extract_requires_from_annotation(annotation: Any) -> SlotRequires | None:
    """Recursively find SlotRequires inside Annotated[...], list[...], tuple[...], dict[...]."""
    if annotation is None:
        return None
    origin = get_origin(annotation)
    if origin is Annotated:
        args = get_args(annotation)
        found = _extract_slot_requires(args[1:])
        return found or _extract_requires_from_annotation(args[0])
    for arg in get_args(annotation):
        found = _extract_requires_from_annotation(arg)
        if found is not None:
            return found
    return None


def walk_model_bindings(
    value: Any,
    *,
    prefix: str,
    out: list[DiscoveredBinding],
    requires: SlotRequires | None = None,
) -> None:
    """Collect every DiscoveredBinding (with SlotRequires) inside a validated config model."""
    if isinstance(value, Slot):
        out.append(
            DiscoveredBinding(
                slot_path=prefix,
                binding=value.binding,
                required_contract=value.contract_key,
                requires=requires,
            )
        )
        return
    if isinstance(value, (OperationBinding, ProgramBinding)):
        out.append(
            DiscoveredBinding(
                slot_path=prefix,
                binding=value,
                required_contract=None,
                requires=requires,
            )
        )
        return
    if isinstance(value, BaseModel):
        for field_name, field_info in type(value).model_fields.items():
            child_val = getattr(value, field_name)
            child_path = f"{prefix}.{field_name}" if prefix else field_name
            field_req = _extract_slot_requires(
                field_info.metadata
            ) or _extract_requires_from_annotation(field_info.annotation)
            walk_model_bindings(child_val, prefix=child_path, out=out, requires=field_req)
        return
    if isinstance(value, Mapping):
        for k, v in value.items():
            child_path = f"{prefix}.{k}" if prefix else str(k)
            walk_model_bindings(v, prefix=child_path, out=out, requires=requires)
        return
    if isinstance(value, (list, tuple)):
        for idx, item in enumerate(value):
            walk_model_bindings(item, prefix=f"{prefix}[{idx}]", out=out, requires=requires)


def _rewrite_container(
    node: Any,
    *,
    catalog: Catalog,
    child_program_id: UUID,
    target_revision: int,
) -> tuple[Any, int]:
    if isinstance(node, BaseModel):
        updates: dict[str, Any] = {}
        total = 0
        for field_name in type(node).model_fields:
            nxt, count = _rewrite_model_node(
                getattr(node, field_name),
                catalog=catalog,
                child_program_id=child_program_id,
                target_revision=target_revision,
            )
            if count > 0:
                updates[field_name] = nxt
                total += count
        return (node.model_copy(update=updates), total) if total > 0 else (node, 0)
    if isinstance(node, Mapping):
        total = 0
        out_map = dict(node)
        for k, v in node.items():
            nxt, count = _rewrite_model_node(
                v,
                catalog=catalog,
                child_program_id=child_program_id,
                target_revision=target_revision,
            )
            if count > 0:
                out_map[k] = nxt
                total += count
        return (out_map, total) if total > 0 else (node, 0)
    if isinstance(node, (list, tuple)):
        total = 0
        out_items: list[Any] = []
        for item in node:
            nxt, count = _rewrite_model_node(
                item,
                catalog=catalog,
                child_program_id=child_program_id,
                target_revision=target_revision,
            )
            out_items.append(nxt)
            total += count
        if total == 0:
            return node, 0
        return (tuple(out_items) if isinstance(node, tuple) else out_items), total
    return node, 0


def _rewrite_model_node(
    node: Any,
    *,
    catalog: Catalog,
    child_program_id: UUID,
    target_revision: int,
) -> tuple[Any, int]:
    if isinstance(node, Slot):
        new_binding, count = _rewrite_model_node(
            node.binding,
            catalog=catalog,
            child_program_id=child_program_id,
            target_revision=target_revision,
        )
        return (type(node)(new_binding), count) if count > 0 else (node, 0)
    if isinstance(node, ProgramBinding):
        if node.program_id == child_program_id:
            return node.model_copy(update={"revision": target_revision}), 1
        if node.inline_coordinator_key is not None and node.inline_config is not None:
            new_inline, count = rewrite_pinned_child_in_model(
                catalog,
                node.inline_coordinator_key,
                node.inline_config,
                child_program_id=child_program_id,
                target_revision=target_revision,
            )
            if count > 0:
                return node.model_copy(update={"inline_config": new_inline}), count
        return node, 0
    if isinstance(node, OperationBinding):
        return node, 0
    return _rewrite_container(
        node,
        catalog=catalog,
        child_program_id=child_program_id,
        target_revision=target_revision,
    )


def rewrite_pinned_child_in_model(
    catalog: Catalog,
    coordinator_key: str,
    config: Mapping[str, JsonValue],
    *,
    child_program_id: UUID,
    target_revision: int,
) -> tuple[dict[str, JsonValue], int]:
    """Schema-guided rewrite updating ONLY genuine ProgramBinding slots (never payload data)."""
    cfg_model = catalog.runtime_config_model("coordinator", coordinator_key)
    validated = cfg_model.model_validate(config)
    updated, count = _rewrite_model_node(
        validated,
        catalog=catalog,
        child_program_id=child_program_id,
        target_revision=target_revision,
    )
    if count == 0:
        return dict(config), 0
    return updated.model_dump(mode="json"), count


def _collect_indexed_bindings(
    catalog: Catalog,
    coordinator_key: str,
    config: Mapping[str, JsonValue],
    *,
    local_prefix: str,
    qualified_prefix: str,
    ops_out: dict[str, IndexedOperationSlot],
    progs_out: dict[str, IndexedProgramSlot],
) -> None:
    cfg_model = catalog.runtime_config_model("coordinator", coordinator_key)
    validated = cfg_model.model_validate(config)
    discovered: list[DiscoveredBinding] = []
    walk_model_bindings(validated, prefix=local_prefix, out=discovered)
    for item in discovered:
        local_slot = item.slot_path
        qual_slot = f"{qualified_prefix}/{local_slot}" if qualified_prefix else local_slot
        if isinstance(item.binding, OperationBinding):
            ops_out[local_slot] = IndexedOperationSlot(
                local_slot=local_slot,
                qualified_slot=qual_slot,
                operation_key=item.binding.operation_key,
                config=dict(item.binding.config),
                approval_policy=item.binding.approval_policy,
                placement_profile=item.binding.placement_profile,
                environment=item.binding.environment,
            )
            continue
        prog = item.binding
        progs_out[local_slot] = IndexedProgramSlot(
            local_slot=local_slot,
            qualified_slot=qual_slot,
            program_id=prog.program_id,
            revision=prog.revision,
            inline_coordinator_key=prog.inline_coordinator_key,
            inline_config=dict(prog.inline_config) if prog.inline_config is not None else None,
            environment_imports=dict(prog.environment_imports),
        )
        if prog.inline_coordinator_key is not None and prog.inline_config is not None:
            _collect_indexed_bindings(
                catalog,
                prog.inline_coordinator_key,
                prog.inline_config,
                local_prefix=f"{local_slot}.inline",
                qualified_prefix=qualified_prefix,
                ops_out=ops_out,
                progs_out=progs_out,
            )


def index_coordinator_bindings(
    catalog: Catalog,
    coordinator_key: str,
    config: Mapping[str, JsonValue],
    *,
    qualified_prefix: str = "",
) -> VerifiedCoordinatorBindings:
    """Build one verified slot index for any Graph or installed Python coordinator & inlines."""
    ops_out: dict[str, IndexedOperationSlot] = {}
    progs_out: dict[str, IndexedProgramSlot] = {}
    _collect_indexed_bindings(
        catalog,
        coordinator_key,
        config,
        local_prefix="",
        qualified_prefix=qualified_prefix,
        ops_out=ops_out,
        progs_out=progs_out,
    )
    return VerifiedCoordinatorBindings(operations=ops_out, programs=progs_out)
