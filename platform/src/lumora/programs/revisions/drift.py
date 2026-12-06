"""Drift detection comparing a frozen RevisionManifest against live catalog, resources, children."""

from collections.abc import Mapping
from uuid import UUID

from pydantic import JsonValue, ValidationError

from lumora.catalog import Catalog, UnknownDescriptorError
from lumora.programs.revisions.bindings import DiscoveredBinding, walk_model_bindings
from lumora.programs.revisions.manifest import (
    DriftItem,
    DriftKind,
    DriftReport,
    PinnedOperationBinding,
    PinnedProgramBinding,
    RevisionManifest,
)
from lumora.programs.store import ProgramStore, require_owned_revision
from lumora.resources.store import ResourceStore
from lumora.sdk import OperationBinding, ProgramBinding


def _collect_operation_configs(
    catalog: Catalog,
    coordinator_key: str,
    config: Mapping[str, JsonValue],
    *,
    prefix: str,
    out: dict[str, dict[str, JsonValue]],
) -> None:
    try:
        cfg_model = catalog.runtime_config_model("coordinator", coordinator_key)
        validated = cfg_model.model_validate(config)
    except UnknownDescriptorError, ValidationError:
        return
    discovered: list[DiscoveredBinding] = []
    walk_model_bindings(validated, prefix=prefix, out=discovered)
    for item in discovered:
        if isinstance(item.binding, OperationBinding):
            out[item.slot_path] = dict(item.binding.config)
        elif (
            isinstance(item.binding, ProgramBinding)
            and item.binding.inline_coordinator_key is not None
            and item.binding.inline_config is not None
        ):
            _collect_operation_configs(
                catalog,
                item.binding.inline_coordinator_key,
                item.binding.inline_config,
                prefix=f"{item.slot_path}.inline",
                out=out,
            )


async def detect_revision_drift(
    *,
    program_id: UUID,
    revision: int,
    owner_id: str,
    catalog: Catalog,
    program_store: ProgramStore,
    resource_store: ResourceStore,
    visited: set[tuple[UUID, int]] | None = None,
) -> DriftReport:
    """Compare frozen RevisionManifest pins against live types, schemas, resources, children."""
    seen = visited if visited is not None else set()
    seen.add((program_id, revision))
    stored = await require_owned_revision(program_store, program_id, revision, owner_id=owner_id)
    manifest = RevisionManifest.model_validate(stored.manifest)
    op_configs: dict[str, dict[str, JsonValue]] = {}
    _collect_operation_configs(
        catalog, stored.coordinator_key, stored.config, prefix="", out=op_configs
    )
    items: list[DriftItem] = []

    _check_root_coordinator(manifest, catalog, items)
    _check_operations(manifest, catalog, op_configs, items)
    await _check_resources(manifest, resource_store, items)
    await _check_child_programs(
        manifest,
        owner_id=owner_id,
        catalog=catalog,
        program_store=program_store,
        resource_store=resource_store,
        visited=seen,
        items=items,
    )

    return DriftReport(
        program_id=program_id,
        revision=revision,
        has_drift=len(items) > 0,
        has_breaking_drift=any(item.severity == "breaking" for item in items),
        items=tuple(items),
    )


def _check_adapter_present(
    adapter_key: str | None,
    slot_path: str,
    catalog: Catalog,
    items: list[DriftItem],
) -> None:
    if adapter_key is None:
        return
    try:
        catalog.adapter(adapter_key)
    except UnknownDescriptorError:
        items.append(
            DriftItem(
                kind=DriftKind.SHAPE_CHANGED,
                target=slot_path,
                pinned=f"adapter:{adapter_key}",
                current="missing",
                severity="breaking",
            )
        )


def _check_root_coordinator(
    manifest: RevisionManifest,
    catalog: Catalog,
    items: list[DriftItem],
) -> None:
    try:
        live_coord = catalog.coordinator(manifest.coordinator_key)
        live_contract = catalog.contract(live_coord.implements)
    except UnknownDescriptorError:
        items.append(
            DriftItem(
                kind=DriftKind.COORDINATOR_REMOVED,
                target=manifest.coordinator_key,
                pinned=manifest.coordinator_key,
                current="missing",
                severity="breaking",
            )
        )
        return
    if (
        live_coord.implements != manifest.contract_key
        or (manifest.config_schema and dict(live_coord.config_schema) != manifest.config_schema)
        or dict(live_contract.metadata.input_schema) != manifest.input_schema
        or dict(live_contract.metadata.output_schema) != manifest.output_schema
    ):
        items.append(
            DriftItem(
                kind=DriftKind.SHAPE_CHANGED,
                target=manifest.coordinator_key,
                pinned=manifest.contract_key,
                current=live_coord.implements,
                severity="breaking",
            )
        )


def _check_single_op_shape(
    op_pin: PinnedOperationBinding,
    catalog: Catalog,
    op_cfg: Mapping[str, JsonValue],
    items: list[DriftItem],
) -> None:
    live_op = catalog.operation(op_pin.operation_key)
    shape = catalog.evaluate_shape(op_pin.operation_key, op_cfg)
    drifted = (
        live_op.effects != op_pin.effects
        or live_op.mediation != op_pin.mediation
        or live_op.supports_reconcile != op_pin.supports_reconcile
        or shape.contract_key != op_pin.effective_contract
        or dict(shape.input_schema) != op_pin.input_schema
        or dict(shape.output_schema) != op_pin.output_schema
        or tuple(shape.required_host_ports) != op_pin.required_host_ports
    )
    if drifted:
        items.append(
            DriftItem(
                kind=DriftKind.SHAPE_CHANGED,
                target=op_pin.slot_path,
                pinned=f"{op_pin.effective_contract}/{op_pin.effects.value}/{op_pin.mediation.value}",
                current=f"{shape.contract_key}/{live_op.effects.value}/{live_op.mediation.value}",
                severity="breaking",
            )
        )
    _check_adapter_present(op_pin.adapter_key, op_pin.slot_path, catalog, items)


def _check_operations(
    manifest: RevisionManifest,
    catalog: Catalog,
    op_configs: Mapping[str, Mapping[str, JsonValue]],
    items: list[DriftItem],
) -> None:
    for op_pin in manifest.operation_bindings:
        try:
            _check_single_op_shape(op_pin, catalog, op_configs.get(op_pin.slot_path, {}), items)
        except UnknownDescriptorError:
            items.append(
                DriftItem(
                    kind=DriftKind.OPERATION_REMOVED,
                    target=op_pin.slot_path,
                    pinned=op_pin.operation_key,
                    current="missing",
                    severity="breaking",
                )
            )


async def _check_resources(
    manifest: RevisionManifest,
    resource_store: ResourceStore,
    items: list[DriftItem],
) -> None:
    for res_pin in manifest.resource_closure:
        live_res = await resource_store.get(res_pin.resource_id)
        if live_res is None:
            items.append(
                DriftItem(
                    kind=DriftKind.RESOURCE_MISSING,
                    target=str(res_pin.resource_id),
                    pinned=f"v{res_pin.version}",
                    current="deleted",
                    severity="breaking",
                )
            )
        elif live_res.version != res_pin.version:
            items.append(
                DriftItem(
                    kind=DriftKind.RESOURCE_VERSION_DRIFT,
                    target=str(res_pin.resource_id),
                    pinned=f"v{res_pin.version}",
                    current=f"v{live_res.version}",
                    severity="advisory",
                )
            )


def _check_inline_child(
    child_pin: PinnedProgramBinding,
    catalog: Catalog,
    items: list[DriftItem],
) -> None:
    assert child_pin.inline_coordinator_key is not None
    try:
        live_inline = catalog.coordinator(child_pin.inline_coordinator_key)
        live_contract = catalog.contract(live_inline.implements)
    except UnknownDescriptorError:
        items.append(
            DriftItem(
                kind=DriftKind.COORDINATOR_REMOVED,
                target=child_pin.slot_path,
                pinned=child_pin.inline_coordinator_key,
                current="missing",
                severity="breaking",
            )
        )
        return
    schema_changed = (
        live_inline.implements != child_pin.effective_contract
        or (
            child_pin.inline_config_schema
            and dict(live_inline.config_schema) != child_pin.inline_config_schema
        )
        or (
            child_pin.inline_input_schema
            and dict(live_contract.metadata.input_schema) != child_pin.inline_input_schema
        )
        or (
            child_pin.inline_output_schema
            and dict(live_contract.metadata.output_schema) != child_pin.inline_output_schema
        )
    )
    if schema_changed:
        items.append(
            DriftItem(
                kind=DriftKind.SHAPE_CHANGED,
                target=child_pin.slot_path,
                pinned=child_pin.effective_contract,
                current=live_inline.implements,
                severity="breaking",
            )
        )
    _check_adapter_present(child_pin.adapter_key, child_pin.slot_path, catalog, items)


async def _check_child_programs(
    manifest: RevisionManifest,
    *,
    owner_id: str,
    catalog: Catalog,
    program_store: ProgramStore,
    resource_store: ResourceStore,
    visited: set[tuple[UUID, int]],
    items: list[DriftItem],
) -> None:
    for child_pin in manifest.program_bindings:
        if child_pin.inline_coordinator_key is not None:
            _check_inline_child(child_pin, catalog, items)
            continue
        if child_pin.program_id is None or child_pin.revision is None:
            continue
        _check_adapter_present(child_pin.adapter_key, child_pin.slot_path, catalog, items)
        child_draft = await program_store.get_draft(child_pin.program_id)
        if (
            child_draft is not None
            and child_draft.latest_revision is not None
            and child_draft.latest_revision > child_pin.revision
        ):
            items.append(
                DriftItem(
                    kind=DriftKind.CHILD_PROGRAM_REVISION_AVAILABLE,
                    target=str(child_pin.program_id),
                    pinned=f"rev {child_pin.revision}",
                    current=f"rev {child_draft.latest_revision}",
                    severity="advisory",
                )
            )
        if (child_pin.program_id, child_pin.revision) not in visited:
            child_report = await detect_revision_drift(
                program_id=child_pin.program_id,
                revision=child_pin.revision,
                owner_id=owner_id,
                catalog=catalog,
                program_store=program_store,
                resource_store=resource_store,
                visited=visited,
            )
            for child_item in child_report.items:
                if child_item.severity == "breaking":
                    items.append(
                        child_item.model_copy(
                            update={"target": f"{child_pin.slot_path}->{child_item.target}"}
                        )
                    )
