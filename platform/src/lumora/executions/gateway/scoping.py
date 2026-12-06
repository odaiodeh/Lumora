"""Per-occurrence Ref[P] DAG scoping and transitive child revision closure for AttemptGateway."""

import secrets
from collections.abc import Mapping
from dataclasses import dataclass
from uuid import UUID

from pydantic import SecretStr

from lumora.admissions.models import AdmissionRecord
from lumora.admissions.validation import verify_stored_revision_digest
from lumora.catalog import Catalog
from lumora.connections.models import PinnedConnectionGrant
from lumora.executions.gateway.errors import GatewayAccessDeniedError
from lumora.executions.gateway.ports import StoredAttemptSession
from lumora.executions.gateway.tokens import (
    AttemptEnvelopePayload,
    AttemptTokenClaims,
    AttemptTokenSigner,
    compute_clamped_token_exp,
    encode_attempt_envelope,
)
from lumora.programs.revisions.manifest import (
    PinnedOperationBinding,
    PinnedResourceRef,
    RevisionManifest,
)
from lumora.programs.store import ProgramStore
from lumora.resources.refs import extract_ref_edges
from lumora.resources.store import ResourceStore


@dataclass(frozen=True)
class VerifiedTransitiveClosure:
    """Integrity-verified root RevisionManifest plus qualified ops, resources & coordinators."""

    manifest: RevisionManifest
    all_operations: tuple[PinnedOperationBinding, ...]
    all_resources: tuple[PinnedResourceRef, ...]
    all_coordinator_keys: tuple[str, ...] = ()


@dataclass(frozen=True)
class ResolvedOccurrenceScope:
    """Least-privilege capability scope bound strictly to ONE pinned Operation occurrence (S-05)."""

    operation_key: str
    slot_path: str
    allowed_resource_ids: tuple[UUID, ...]
    scoped_grants: tuple[PinnedConnectionGrant, ...]
    grant_connection_by_resource: dict[UUID, UUID]


async def load_transitive_revision_closure(
    program_store: ProgramStore,
    record: AdmissionRecord,
) -> VerifiedTransitiveClosure:
    """Re-read and verify root + transitive pinned child RevisionManifests with qualified paths."""
    rev = await program_store.get_revision(record.program_id, record.program_revision)
    if rev is None:
        raise GatewayAccessDeniedError(
            f"Published Program {record.program_id}@{record.program_revision} not found"
        )
    root_manifest = RevisionManifest.model_validate(rev.manifest)
    verify_stored_revision_digest(rev, root_manifest)
    if root_manifest.content_digest != record.manifest_digest:
        raise GatewayAccessDeniedError("Revision digest no longer matches AdmissionRecord")

    ops_out: list[PinnedOperationBinding] = []
    res_out: dict[UUID, PinnedResourceRef] = {}
    coords_out: list[str] = []
    visited: set[tuple[UUID, int, str]] = {(record.program_id, record.program_revision, "")}

    async def _walk(manifest: RevisionManifest, prefix: str) -> None:
        if manifest.coordinator_key not in coords_out:
            coords_out.append(manifest.coordinator_key)
        for op in manifest.operation_bindings:
            qualified_slot = f"{prefix}/{op.slot_path}" if prefix else op.slot_path
            ops_out.append(op.model_copy(update={"slot_path": qualified_slot}))
        for res in manifest.resource_closure:
            existing = res_out.get(res.resource_id)
            if existing is not None and existing.version != res.version:
                raise GatewayAccessDeniedError(
                    f"Conflicting pinned versions for Resource {res.resource_id} in closure"
                )
            res_out[res.resource_id] = res
        for child in manifest.program_bindings:
            if child.program_id is None or child.revision is None:
                continue
            child_prefix = f"{prefix}/{child.slot_path}" if prefix else child.slot_path
            key = (child.program_id, child.revision, child_prefix)
            if key in visited:
                continue
            visited.add(key)
            child_rev = await program_store.get_revision(child.program_id, child.revision)
            if child_rev is None or child_rev.owner_id != record.program_owner_id:
                raise GatewayAccessDeniedError(
                    f"Pinned child Program {child.program_id}@{child.revision} missing or unowned"
                )
            child_manifest = RevisionManifest.model_validate(child_rev.manifest)
            verify_stored_revision_digest(child_rev, child_manifest)
            if child.content_digest and child_manifest.content_digest != child.content_digest:
                raise GatewayAccessDeniedError(
                    f"Pinned child Program {child.program_id}@{child.revision} digest mismatch"
                )
            await _walk(child_manifest, child_prefix)

    await _walk(root_manifest, "")
    sorted_res = tuple(sorted(res_out.values(), key=lambda r: str(r.resource_id)))
    return VerifiedTransitiveClosure(
        manifest=root_manifest,
        all_operations=tuple(ops_out),
        all_resources=sorted_res,
        all_coordinator_keys=tuple(coords_out),
    )


async def _collect_transitive_refs(
    catalog: Catalog,
    resource_store: ResourceStore,
    seed_ids: tuple[UUID, ...],
    *,
    owner_id: str,
    pinned_by_id: Mapping[UUID, PinnedResourceRef],
) -> set[UUID]:
    reachable: set[UUID] = set()
    queue = list(seed_ids)
    while queue:
        rid = queue.pop()
        if rid in reachable:
            continue
        pinned = pinned_by_id.get(rid)
        if pinned is None:
            raise GatewayAccessDeniedError(
                f"Resource {rid} is outside the admitted RevisionManifest closure"
            )
        saved = await resource_store.get(rid)
        if saved is None or saved.owner_id != owner_id:
            raise GatewayAccessDeniedError(f"Resource {rid} missing or inaccessible")
        if saved.version != pinned.version or saved.type_key != pinned.type_key:
            raise GatewayAccessDeniedError(
                f"Resource {rid} drifted from pinned version {pinned.version} "
                f"(found v{saved.version})"
            )
        reachable.add(rid)
        desc = catalog.resource(saved.type_key)
        for edge in extract_ref_edges(saved.config, desc.ref_fields):
            if edge.target_id not in reachable:
                queue.append(edge.target_id)
    return reachable


async def resolve_occurrence_scope(
    *,
    catalog: Catalog,
    resource_store: ResourceStore,
    closure: VerifiedTransitiveClosure,
    record: AdmissionRecord,
    slot_path: str | None = None,
    operation_key: str | None = None,
    allowed_resource_ids: tuple[UUID, ...] | None = None,
) -> ResolvedOccurrenceScope:
    """Resolve least-privilege resource & Connection grant scope for ONE pinned occurrence."""
    pinned_by_id = {r.resource_id: r for r in closure.all_resources}
    resolved_binding: PinnedOperationBinding | None = None

    if slot_path is not None:
        matches = [op for op in closure.all_operations if op.slot_path == slot_path]
        if len(matches) != 1:
            raise GatewayAccessDeniedError(
                f"Operation occurrence slot_path={slot_path!r} is missing or ambiguous"
            )
        resolved_binding = matches[0]
        if operation_key is not None and resolved_binding.operation_key != operation_key:
            raise GatewayAccessDeniedError(
                f"Slot {slot_path!r} pins {resolved_binding.operation_key!r}, not {operation_key!r}"
            )
    elif operation_key is not None:
        matches = [op for op in closure.all_operations if op.operation_key == operation_key]
        if len(matches) != 1:
            raise GatewayAccessDeniedError(
                f"Operation {operation_key!r} is missing or ambiguous; specify slot_path explicitly"
            )
        resolved_binding = matches[0]
    elif len(closure.all_operations) == 1:
        resolved_binding = closure.all_operations[0]

    if resolved_binding is None:
        raise GatewayAccessDeniedError(
            "Multi-step program requires explicit slot_path or operation_key for per-step scoping"
        )

    op_dag = await _collect_transitive_refs(
        catalog,
        resource_store,
        resolved_binding.resource_refs,
        owner_id=record.program_owner_id,
        pinned_by_id=pinned_by_id,
    )
    if allowed_resource_ids is not None:
        requested = set(allowed_resource_ids)
        if not requested.issubset(op_dag):
            raise GatewayAccessDeniedError(
                "Requested allowed_resource_ids exceed target operation's pinned Ref[P] DAG"
            )
        scoped_set = requested
    else:
        scoped_set = op_dag

    scoped_resources = tuple(sorted(scoped_set, key=str))
    scoped_grants = tuple(g for g in record.grants if g.resource_id in scoped_set)
    grant_map = {g.resource_id: g.connection_id for g in scoped_grants}
    return ResolvedOccurrenceScope(
        operation_key=resolved_binding.operation_key,
        slot_path=resolved_binding.slot_path,
        allowed_resource_ids=scoped_resources,
        scoped_grants=scoped_grants,
        grant_connection_by_resource=grant_map,
    )


def build_signed_attempt_session(
    *,
    signer: AttemptTokenSigner,
    record: AdmissionRecord,
    scope: ResolvedOccurrenceScope,
    call_key: str,
    attempt: int,
    reserved_microusd: int | None,
    effective_deadline_ms: int | None,
    now_ms: int,
    ttl_seconds: int,
    proxy_required: bool,
    gateway_url: str,
) -> tuple[bytes, str, StoredAttemptSession]:
    """Build clamped AttemptTokenClaims, signed RE-09 envelope bytes, and StoredAttemptSession."""
    now_sec = now_ms // 1000
    exp = compute_clamped_token_exp(
        now_seconds=now_sec,
        ttl_seconds=ttl_seconds,
        deadline_epoch_ms=effective_deadline_ms,
    )
    claims = AttemptTokenClaims(
        token_id=f"atk_{secrets.token_urlsafe(24)}",
        root_execution_id=record.root_execution_id,
        execution_id=record.execution_id,
        admission_id=record.admission_id,
        tenant_id=record.tenant_id,
        principal_id=record.principal_id,
        program_owner_id=record.program_owner_id,
        call_key=call_key,
        attempt=attempt,
        placement=record.placement,
        operation_key=scope.operation_key,
        allowed_resource_ids=scope.allowed_resource_ids,
        grant_versions={str(g.connection_id): g.grant_version for g in scope.scoped_grants},
        budget_scope_ids=record.budget.scope_ids if record.budget is not None else (),
        max_attempt_microusd=reserved_microusd,
        iat=now_sec,
        exp=exp,
    )
    signed = signer.sign(claims)
    stored = StoredAttemptSession(
        claims=claims,
        operation_key=scope.operation_key,
        slot_path=scope.slot_path,
        egress_proxy_required=proxy_required,
        grant_connection_by_resource=scope.grant_connection_by_resource,
        created_at_epoch_ms=now_ms,
    )
    envelope = AttemptEnvelopePayload(
        attempt_token=SecretStr(signed),
        gateway_url=gateway_url.rstrip("/"),
        root_execution_id=record.root_execution_id,
        execution_id=record.execution_id,
        call_key=call_key,
        attempt=attempt,
        deadline_epoch_ms=effective_deadline_ms,
        egress_proxy_required=proxy_required,
    )
    return encode_attempt_envelope(envelope), signed, stored
