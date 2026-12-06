"""Recursive revision integrity, drift, and sandbox containment checks for AdmitExecution."""

from dataclasses import dataclass
from uuid import UUID

from pydantic import JsonValue

from lumora.admissions.errors import (
    AdmissionDeniedError,
    AdmissionNotFoundError,
    AdmissionValidationError,
)
from lumora.admissions.models import AdmitExecutionRequest
from lumora.admissions.ports import ProgramExecutionAuthorizer
from lumora.catalog import Catalog, UnknownDescriptorError
from lumora.operations.mediation import ExecutionPlacement
from lumora.programs.revisions.drift import detect_revision_drift
from lumora.programs.revisions.manifest import (
    PinnedOperationBinding,
    PinnedResourceRef,
    RevisionManifest,
    compute_manifest_digest,
    strip_visual_layout,
)
from lumora.programs.store import ProgramStore, StoredRevisionRecord
from lumora.resources.store import ResourceStore
from lumora.sdk import Mediation, TrustTier


@dataclass(frozen=True)
class VerifiedRevisionClosure:
    """Verified root revision, manifest, and flattened transitive operation/resource closure."""

    record: StoredRevisionRecord
    manifest: RevisionManifest
    all_operations: tuple[PinnedOperationBinding, ...]
    all_resources: tuple[PinnedResourceRef, ...]


def verify_stored_revision_digest(
    rev: StoredRevisionRecord,
    manifest: RevisionManifest,
) -> None:
    """Recompute canonical semantic digest from stored config+manifest and verify integrity."""
    semantic_config = strip_visual_layout(rev.coordinator_key, dict(rev.config))
    digest_input: dict[str, JsonValue] = {
        "coordinator_key": rev.coordinator_key,
        "contract_key": manifest.contract_key,
        "semantic_config": semantic_config,
        "operation_bindings": [b.model_dump(mode="json") for b in manifest.operation_bindings],
        "program_bindings": [b.model_dump(mode="json") for b in manifest.program_bindings],
        "resource_closure": [r.model_dump(mode="json") for r in manifest.resource_closure],
    }
    expected = compute_manifest_digest(digest_input)
    if (
        manifest.content_digest != rev.content_digest
        or manifest.content_digest != expected
        or rev.coordinator_key != manifest.coordinator_key
    ):
        raise AdmissionValidationError(
            f"RevisionManifest digest mismatch for {rev.program_id}@{rev.revision}"
        )


def _check_operations_placement(
    catalog: Catalog,
    operations: tuple[PinnedOperationBinding, ...],
    *,
    placement: ExecutionPlacement,
    scope_prefix: str,
) -> None:
    for op in operations:
        try:
            desc = catalog.operation(op.operation_key)
        except UnknownDescriptorError:
            raise AdmissionDeniedError(
                f"Operation {op.operation_key!r} at {scope_prefix}{op.slot_path!r} "
                "is missing from catalog"
            ) from None
        needs_sandbox = (
            op.mediation is Mediation.NONE
            or op.placement_profile == "sandboxed"
            or desc.mediation is Mediation.NONE
            or desc.trust_tier is TrustTier.UNTRUSTED_SANDBOX
        )
        if needs_sandbox and placement is not ExecutionPlacement.SANDBOXED:
            raise AdmissionDeniedError(
                f"Operation {op.operation_key!r} at {scope_prefix}{op.slot_path!r} requires "
                f"SANDBOXED placement, not {placement.value!r} (S-01/S-02)"
            )


async def _collect_transitive_closure(
    *,
    catalog: Catalog,
    program_store: ProgramStore,
    manifest: RevisionManifest,
    owner_id: str,
    placement: ExecutionPlacement,
    scope_prefix: str,
    visited: set[tuple[UUID, int]],
    ops_out: list[PinnedOperationBinding],
    res_out: dict[UUID, PinnedResourceRef],
) -> None:
    _check_operations_placement(
        catalog,
        manifest.operation_bindings,
        placement=placement,
        scope_prefix=scope_prefix,
    )
    ops_out.extend(manifest.operation_bindings)
    for res in manifest.resource_closure:
        res_out[res.resource_id] = res

    for child in manifest.program_bindings:
        if child.program_id is None or child.revision is None:
            continue
        key = (child.program_id, child.revision)
        if key in visited:
            continue
        visited.add(key)
        child_rev = await program_store.get_revision(child.program_id, child.revision)
        if child_rev is None or child_rev.owner_id != owner_id:
            raise AdmissionDeniedError(
                f"Pinned child Program {child.program_id}@{child.revision} is missing or unowned"
            )
        child_manifest = RevisionManifest.model_validate(child_rev.manifest)
        verify_stored_revision_digest(child_rev, child_manifest)
        if child.content_digest and child_manifest.content_digest != child.content_digest:
            raise AdmissionValidationError(
                f"Pinned child Program {child.program_id}@{child.revision} digest mismatch"
            )
        await _collect_transitive_closure(
            catalog=catalog,
            program_store=program_store,
            manifest=child_manifest,
            owner_id=owner_id,
            placement=placement,
            scope_prefix=f"{scope_prefix}{child.slot_path}->",
            visited=visited,
            ops_out=ops_out,
            res_out=res_out,
        )


async def load_and_verify_revision_closure(
    *,
    request: AdmitExecutionRequest,
    program_owner: str,
    catalog: Catalog,
    program_store: ProgramStore,
    resource_store: ResourceStore,
    authorizer: ProgramExecutionAuthorizer | None,
) -> VerifiedRevisionClosure:
    """Verify authorization, semantic digest, breaking drift, and recursive child containment."""
    rev = await program_store.get_revision(request.program_id, request.program_revision)
    if rev is None:
        raise AdmissionNotFoundError(
            f"Published Program {request.program_id}@{request.program_revision} not found"
        )
    if rev.owner_id != program_owner:
        raise AdmissionDeniedError(
            f"Program {request.program_id}@{request.program_revision} is not owned by "
            f"{program_owner!r}"
        )
    if request.principal_id != rev.owner_id:
        allowed = (
            await authorizer.can_execute(
                tenant_id=request.tenant_id,
                principal_id=request.principal_id,
                program_id=request.program_id,
                program_owner_id=rev.owner_id,
                program_revision=request.program_revision,
            )
            if authorizer is not None
            else False
        )
        if not allowed:
            raise AdmissionDeniedError(
                f"Principal {request.principal_id!r} is not authorized to execute "
                f"Program {request.program_id}@{request.program_revision}"
            )

    manifest = RevisionManifest.model_validate(rev.manifest)
    verify_stored_revision_digest(rev, manifest)

    drift = await detect_revision_drift(
        program_id=request.program_id,
        revision=request.program_revision,
        owner_id=rev.owner_id,
        catalog=catalog,
        program_store=program_store,
        resource_store=resource_store,
    )
    if drift.has_breaking_drift:
        reasons = ", ".join(
            f"{item.kind.value}:{item.target}"
            for item in drift.items
            if item.severity == "breaking"
        )
        raise AdmissionDeniedError(
            f"Program {request.program_id}@{request.program_revision} has breaking drift "
            f"({reasons}); republish required"
        )

    ops_out: list[PinnedOperationBinding] = []
    res_out: dict[UUID, PinnedResourceRef] = {}
    await _collect_transitive_closure(
        catalog=catalog,
        program_store=program_store,
        manifest=manifest,
        owner_id=rev.owner_id,
        placement=request.placement,
        scope_prefix="",
        visited={(request.program_id, request.program_revision)},
        ops_out=ops_out,
        res_out=res_out,
    )
    sorted_resources = tuple(sorted(res_out.values(), key=lambda r: str(r.resource_id)))
    return VerifiedRevisionClosure(
        record=rev,
        manifest=manifest,
        all_operations=tuple(ops_out),
        all_resources=sorted_resources,
    )
