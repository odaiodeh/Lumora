"""Program Publish, RevisionManifest lockfiles, DriftDetector, and adoption (DP6, K-08)."""

import uuid
from collections.abc import Mapping
from typing import Any, Protocol
from uuid import UUID

from pydantic import JsonValue, ValidationError

from lumora.catalog import Catalog
from lumora.operations import ExecutionPlacement, MediationGate
from lumora.programs.errors import (
    ProgramAccessError,
    ProgramNotFoundError,
    ProgramValidationError,
    RevisionDriftError,
    format_validation_error,
)
from lumora.programs.graph.models import GraphConfig
from lumora.programs.graph.validation import validate_graph
from lumora.programs.revisions.bindings import (
    DiscoveredBinding,
    rewrite_pinned_child_in_model,
    walk_model_bindings,
)
from lumora.programs.revisions.closure import (
    PublishCollector,
    assert_slot_requires,
    collect_resource_closure,
    resolve_slot_adapter_key,
    validate_operation_config,
)
from lumora.programs.revisions.drift import detect_revision_drift
from lumora.programs.revisions.manifest import (
    DriftReport,
    PinnedOperationBinding,
    PinnedProgramBinding,
    RevisionManifest,
    compute_manifest_digest,
    strip_visual_layout,
)
from lumora.programs.store import (
    ProgramDraftRecord,
    ProgramStore,
    StoredRevisionRecord,
    require_owned_revision,
)
from lumora.resources.refs import extract_ref_edges
from lumora.resources.store import ResourceStore
from lumora.sdk import OperationBinding, ProgramBinding, SlotRequires


class PublishPolicyHook(Protocol):
    """Downward port allowing DP9 AdmissionPolicy to gate DP6 Publish without upward imports."""

    def check_publish(self, manifest: RevisionManifest) -> Any: ...


class ProgramPublishService:
    """Manages Program drafts, immutable non-secret RevisionManifests, drift, and republish."""

    def __init__(
        self,
        catalog: Catalog,
        program_store: ProgramStore,
        resource_store: ResourceStore,
        *,
        mediation_gate: MediationGate | None = None,
        policy_hook: PublishPolicyHook | None = None,
    ) -> None:
        self._catalog = catalog
        self._programs = program_store
        self._resources = resource_store
        self._mediation_gate = mediation_gate or MediationGate()
        self._policy_hook = policy_hook

    async def create_draft(
        self,
        owner_id: str,
        *,
        name: str,
        coordinator_key: str,
        config: dict[str, JsonValue] | None = None,
        program_id: UUID | None = None,
    ) -> ProgramDraftRecord:
        """Create a mutable Program draft (incomplete configs are allowed before Publish)."""
        self._catalog.coordinator(coordinator_key)
        rec = ProgramDraftRecord(
            program_id=program_id or uuid.uuid4(),
            owner_id=owner_id,
            name=name,
            coordinator_key=coordinator_key,
            config=dict(config or {}),
        )
        return await self._programs.create_draft(rec)

    async def get_draft(self, program_id: UUID, owner_id: str) -> ProgramDraftRecord:
        rec = await self._programs.get_draft(program_id)
        if rec is None:
            raise ProgramNotFoundError(f"Program {program_id} not found")
        if rec.owner_id != owner_id:
            raise ProgramAccessError(f"Program {program_id} belongs to another owner")
        return rec

    async def list_drafts(self, owner_id: str) -> tuple[ProgramDraftRecord, ...]:
        return await self._programs.list_drafts(owner_id)

    async def update_draft(
        self,
        program_id: UUID,
        owner_id: str,
        *,
        config: dict[str, JsonValue],
        name: str | None = None,
        expected_version: int | None = None,
    ) -> ProgramDraftRecord:
        existing = await self.get_draft(program_id, owner_id)
        updated = existing.model_copy(
            update={
                "name": name if name is not None else existing.name,
                "config": dict(config),
            }
        )
        return await self._programs.update_draft(updated, expected_version=expected_version)

    async def delete_draft(
        self,
        program_id: UUID,
        owner_id: str,
        *,
        expected_version: int | None = None,
    ) -> None:
        await self._programs.delete_draft(program_id, owner_id, expected_version=expected_version)

    async def _validate_coordinator_body(
        self,
        coordinator_key: str,
        config: Mapping[str, JsonValue],
        *,
        owner_id: str,
        path_prefix: str,
        collector: PublishCollector,
    ) -> None:
        self._catalog.coordinator(coordinator_key)
        cfg_model = self._catalog.runtime_config_model("coordinator", coordinator_key)
        try:
            cfg = cfg_model.model_validate(config)
        except ValidationError as exc:
            raise ProgramValidationError(
                f"Invalid configuration for {coordinator_key!r} at {path_prefix or 'root'}: "
                f"{format_validation_error(exc)}"
            ) from None
        if isinstance(cfg, GraphConfig):
            validate_graph(cfg)

        bindings: list[DiscoveredBinding] = []
        walk_model_bindings(cfg, prefix=path_prefix, out=bindings)
        for item in bindings:
            if isinstance(item.binding, OperationBinding):
                await self._pin_operation_binding(
                    item.slot_path,
                    item.binding,
                    required_contract=item.required_contract,
                    requires=item.requires,
                    owner_id=owner_id,
                    collector=collector,
                )
            else:
                await self._pin_program_binding(
                    item.slot_path,
                    item.binding,
                    required_contract=item.required_contract,
                    requires=item.requires,
                    owner_id=owner_id,
                    collector=collector,
                )

    async def _pin_operation_binding(
        self,
        slot_path: str,
        binding: OperationBinding,
        *,
        required_contract: str | None,
        requires: SlotRequires | None,
        owner_id: str,
        collector: PublishCollector,
    ) -> None:
        desc = self._catalog.operation(binding.operation_key)
        effective_cfg = validate_operation_config(
            self._catalog, desc, binding.config, slot_path=slot_path
        )
        shape = self._catalog.evaluate_shape(binding.operation_key, effective_cfg)

        placement = (
            ExecutionPlacement.SANDBOXED
            if binding.placement_profile == "sandboxed"
            or (self._mediation_gate.requires_sandbox(desc) and binding.placement_profile is None)
            else ExecutionPlacement.TRUSTED
        )
        self._mediation_gate.check(desc, shape, placement=placement)

        adapter_key = resolve_slot_adapter_key(
            self._catalog,
            target_contract=shape.contract_key,
            required_contract=required_contract,
            label=f"Operation {binding.operation_key!r}",
        )
        assert_slot_requires(
            self._catalog,
            desc,
            effective_contract=shape.contract_key,
            requires=requires,
            slot_path=slot_path,
            target_key=binding.operation_key,
        )

        edges = extract_ref_edges(effective_cfg, desc.ref_fields)
        op_visited: set[UUID] = set()
        await collect_resource_closure(
            self._catalog,
            self._resources,
            [(e.target_id, e.required_port) for e in edges],
            owner_id=owner_id,
            collector=collector,
            visited=op_visited,
        )
        collector.op_bindings.append(
            PinnedOperationBinding(
                slot_path=slot_path,
                operation_key=binding.operation_key,
                effective_contract=shape.contract_key,
                input_schema=shape.input_schema,
                output_schema=shape.output_schema,
                effects=desc.effects,
                mediation=desc.mediation,
                supports_reconcile=desc.supports_reconcile,
                adapter_key=adapter_key,
                required_host_ports=shape.required_host_ports,
                placement_profile=binding.placement_profile,
                resource_refs=tuple(sorted(op_visited, key=str)),
            )
        )

    async def _pin_program_binding(
        self,
        slot_path: str,
        binding: ProgramBinding,
        *,
        required_contract: str | None,
        requires: SlotRequires | None,
        owner_id: str,
        collector: PublishCollector,
    ) -> None:
        if binding.inline_coordinator_key is not None and binding.inline_config is not None:
            coord_desc = self._catalog.coordinator(binding.inline_coordinator_key)
            coord_contract = self._catalog.contract(coord_desc.implements)
            adapter_key = resolve_slot_adapter_key(
                self._catalog,
                target_contract=coord_desc.implements,
                required_contract=required_contract,
                label=f"Inline coordinator {binding.inline_coordinator_key!r}",
            )
            assert_slot_requires(
                self._catalog,
                coord_desc,
                effective_contract=coord_desc.implements,
                requires=requires,
                slot_path=slot_path,
                target_key=binding.inline_coordinator_key,
            )
            collector.prog_bindings.append(
                PinnedProgramBinding(
                    slot_path=slot_path,
                    inline_coordinator_key=binding.inline_coordinator_key,
                    inline_config_schema=dict(coord_desc.config_schema),
                    inline_input_schema=dict(coord_contract.metadata.input_schema),
                    inline_output_schema=dict(coord_contract.metadata.output_schema),
                    adapter_key=adapter_key,
                    effective_contract=coord_desc.implements,
                    environment_imports=dict(binding.environment_imports),
                )
            )
            await self._validate_coordinator_body(
                binding.inline_coordinator_key,
                binding.inline_config,
                owner_id=owner_id,
                path_prefix=f"{slot_path}.inline",
                collector=collector,
            )
            return

        assert binding.program_id is not None and binding.revision is not None
        child_rev = await require_owned_revision(
            self._programs, binding.program_id, binding.revision, owner_id=owner_id
        )
        child_manifest = RevisionManifest.model_validate(child_rev.manifest)
        child_coord = self._catalog.coordinator(child_manifest.coordinator_key)
        adapter_key = resolve_slot_adapter_key(
            self._catalog,
            target_contract=child_manifest.contract_key,
            required_contract=required_contract,
            label=f"Pinned Program {binding.program_id}@{binding.revision}",
        )
        assert_slot_requires(
            self._catalog,
            child_coord,
            effective_contract=child_manifest.contract_key,
            requires=requires,
            slot_path=slot_path,
            target_key=f"{binding.program_id}@{binding.revision}",
        )
        for res_ref in child_manifest.resource_closure:
            collector.resources[res_ref.resource_id] = res_ref
        collector.prog_bindings.append(
            PinnedProgramBinding(
                slot_path=slot_path,
                program_id=binding.program_id,
                revision=binding.revision,
                content_digest=child_rev.content_digest,
                adapter_key=adapter_key,
                effective_contract=child_manifest.contract_key,
                environment_imports=dict(binding.environment_imports),
            )
        )

    async def publish(self, program_id: UUID, owner_id: str) -> StoredRevisionRecord:
        """Validate draft completely and freeze an immutable non-secret RevisionManifest (K-08)."""
        draft = await self.get_draft(program_id, owner_id)
        collector = PublishCollector()
        await self._validate_coordinator_body(
            draft.coordinator_key,
            draft.config,
            owner_id=owner_id,
            path_prefix="",
            collector=collector,
        )
        coord_desc = self._catalog.coordinator(draft.coordinator_key)
        contract_desc = self._catalog.contract(coord_desc.implements)
        existing_revs = await self._programs.list_revisions(program_id)
        max_stored = max((r.revision for r in existing_revs), default=0)
        next_revision = max(draft.latest_revision or 0, max_stored) + 1

        semantic_config = strip_visual_layout(draft.coordinator_key, draft.config)
        sorted_resources = tuple(
            sorted(collector.resources.values(), key=lambda r: str(r.resource_id))
        )
        digest_input: dict[str, JsonValue] = {
            "coordinator_key": draft.coordinator_key,
            "contract_key": coord_desc.implements,
            "semantic_config": semantic_config,
            "operation_bindings": [b.model_dump(mode="json") for b in collector.op_bindings],
            "program_bindings": [b.model_dump(mode="json") for b in collector.prog_bindings],
            "resource_closure": [r.model_dump(mode="json") for r in sorted_resources],
        }
        digest = compute_manifest_digest(digest_input)
        manifest = RevisionManifest(
            program_id=draft.program_id,
            revision=next_revision,
            owner_id=owner_id,
            name=draft.name,
            coordinator_key=draft.coordinator_key,
            contract_key=coord_desc.implements,
            config_schema=dict(coord_desc.config_schema),
            input_schema=dict(contract_desc.metadata.input_schema),
            output_schema=dict(contract_desc.metadata.output_schema),
            operation_bindings=tuple(collector.op_bindings),
            program_bindings=tuple(collector.prog_bindings),
            resource_closure=sorted_resources,
            content_digest=digest,
        )
        if self._policy_hook is not None:
            self._policy_hook.check_publish(manifest)
        manifest_dict = manifest.model_dump(mode="json")
        if "$ref:" in str(manifest_dict):
            raise RevisionDriftError("Legacy $ref: token is forbidden in RevisionManifest")
        record = StoredRevisionRecord(
            program_id=draft.program_id,
            revision=next_revision,
            owner_id=owner_id,
            name=draft.name,
            coordinator_key=draft.coordinator_key,
            config=dict(draft.config),
            manifest=manifest_dict,
            content_digest=digest,
        )
        return await self._programs.save_revision(record)

    async def republish(self, program_id: UUID, owner_id: str) -> StoredRevisionRecord:
        """1-click republish creating revision N+1 from the current draft and live resources."""
        return await self.publish(program_id, owner_id)

    async def adopt_child_revision(
        self,
        program_id: UUID,
        owner_id: str,
        *,
        child_program_id: UUID,
        target_revision: int,
    ) -> ProgramDraftRecord:
        """Update pinned references to child_program_id in the draft to target_revision."""
        await require_owned_revision(
            self._programs, child_program_id, target_revision, owner_id=owner_id
        )
        draft = await self.get_draft(program_id, owner_id)
        try:
            new_cfg, count = rewrite_pinned_child_in_model(
                self._catalog,
                draft.coordinator_key,
                draft.config,
                child_program_id=child_program_id,
                target_revision=target_revision,
            )
        except ValidationError as exc:
            raise ProgramValidationError(
                f"Cannot adopt child revision in invalid draft: {format_validation_error(exc)}"
            ) from None
        if count == 0:
            raise ProgramValidationError(
                f"Program {program_id} does not pin child Program {child_program_id}"
            )
        return await self.update_draft(
            program_id, owner_id, config=new_cfg, expected_version=draft.version
        )

    async def detect_drift(
        self,
        program_id: UUID,
        revision: int,
        owner_id: str,
    ) -> DriftReport:
        """Inspect a frozen RevisionManifest against live catalog, resources, and children."""
        return await detect_revision_drift(
            program_id=program_id,
            revision=revision,
            owner_id=owner_id,
            catalog=self._catalog,
            program_store=self._programs,
            resource_store=self._resources,
        )
