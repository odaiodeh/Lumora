"""Recursive revision integrity, drift, and sandbox containment checks for AdmitExecution."""

from collections.abc import Mapping
from dataclasses import dataclass
from uuid import UUID

from lumora.admissions.errors import (
    AdmissionDeniedError,
    AdmissionNotFoundError,
    AdmissionValidationError,
)
from lumora.admissions.models import AdmitExecutionRequest, extract_connection_requirement
from lumora.admissions.ports import ProgramExecutionAuthorizer
from lumora.catalog import Catalog, UnknownDescriptorError
from lumora.connections.errors import RemoteConnectionPolicyDeniedError
from lumora.connections.models import PinnedConnectionGrant
from lumora.connections.service import ConnectionService
from lumora.operations.mediation import ExecutionPlacement
from lumora.programs.errors import ProgramAccessError, ProgramValidationError
from lumora.programs.revisions.drift import detect_revision_drift
from lumora.programs.revisions.environments import (
    ProfileCatalogPort,
    resolve_operation_environment_scope,
    resolve_pinned_operation_placement,
    validate_child_environment_imports,
    validate_declared_environments,
)
from lumora.programs.revisions.manifest import (
    PinnedOperationBinding,
    PinnedResourceRef,
    RevisionManifest,
    compute_revision_content_digest,
)
from lumora.programs.store import ProgramStore, StoredRevisionRecord
from lumora.resources.store import ResourceStore
from lumora.sdk import (
    ConnectionTokenPort,
    HttpAuth,
    Mediation,
    PrincipalMode,
    TrustTier,
    get_host_port_metadata,
    get_port_metadata,
)

_HTTP_AUTH_PORT_KEY = get_port_metadata(HttpAuth).key
_CONNECTION_TOKEN_HOST_PORT_KEY = get_host_port_metadata(ConnectionTokenPort).key


@dataclass(frozen=True)
class VerifiedRevisionClosure:
    """Verified root revision, manifest, and flattened transitive operation/resource closure."""

    record: StoredRevisionRecord
    manifest: RevisionManifest
    all_operations: tuple[PinnedOperationBinding, ...]
    all_resources: tuple[PinnedResourceRef, ...]
    operation_placements: Mapping[str, ExecutionPlacement]


def verify_stored_revision_digest(
    rev: StoredRevisionRecord,
    manifest: RevisionManifest,
) -> None:
    """Recompute canonical semantic digest from stored config+manifest and verify integrity."""
    expected = compute_revision_content_digest(
        coordinator_key=rev.coordinator_key,
        contract_key=manifest.contract_key,
        config=rev.config,
        operation_bindings=manifest.operation_bindings,
        program_bindings=manifest.program_bindings,
        resource_closure=manifest.resource_closure,
        environments=manifest.environments,
    )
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
    manifest: RevisionManifest,
    *,
    env_placements: Mapping[str, ExecutionPlacement | None],
    principal_id: str,
    profile_catalog: ProfileCatalogPort | None,
    placement: ExecutionPlacement,
    scope_prefix: str,
    ops_out: list[PinnedOperationBinding],
    placements_out: dict[str, ExecutionPlacement],
) -> None:
    for op in manifest.operation_bindings:
        try:
            desc = catalog.operation(op.operation_key)
        except UnknownDescriptorError:
            raise AdmissionDeniedError(
                f"Operation {op.operation_key!r} at {scope_prefix}{op.slot_path!r} "
                "is missing from catalog"
            ) from None
        qualified_slot = f"{scope_prefix}{op.slot_path}"
        try:
            op_envs, op_env_placements = resolve_operation_environment_scope(
                manifest,
                op.slot_path,
                root_environments=manifest.environments,
                root_env_placements=env_placements,
                owner_id=principal_id,
                profile_catalog=profile_catalog,
                scope_prefix=scope_prefix,
            )
            eff_place = resolve_pinned_operation_placement(
                operation_key=op.operation_key,
                slot_path=qualified_slot,
                environment=op.environment,
                placement_profile=op.placement_profile,
                desc=desc,
                declared_environments=op_envs,
                env_placements=op_env_placements,
                owner_id=principal_id,
                profile_catalog=profile_catalog,
                admission_placement=placement,
            )
        except ProgramAccessError as exc:
            raise AdmissionDeniedError(str(exc)) from None
        except ProgramValidationError as exc:
            raise AdmissionValidationError(str(exc)) from None
        needs_sandbox = (
            op.mediation is Mediation.NONE
            or op.placement_profile == "sandboxed"
            or desc.mediation is Mediation.NONE
            or desc.trust_tier is TrustTier.UNTRUSTED_SANDBOX
        )
        if needs_sandbox and eff_place is not ExecutionPlacement.SANDBOXED:
            raise AdmissionDeniedError(
                f"Operation {op.operation_key!r} at {qualified_slot!r} requires "
                f"SANDBOXED placement, not {eff_place.value!r} (S-01/S-02)"
            )
        ops_out.append(op.model_copy(update={"slot_path": qualified_slot}))
        placements_out[qualified_slot] = eff_place


def _resolve_closure_env_placements(
    manifest: RevisionManifest,
    *,
    principal_id: str,
    profile_catalog: ProfileCatalogPort | None,
    scope_prefix: str,
    supplied_env_placements: Mapping[str, ExecutionPlacement | None],
) -> dict[str, ExecutionPlacement | None]:
    try:
        env_placements = validate_declared_environments(
            manifest.environments,
            owner_id=principal_id,
            profile_catalog=profile_catalog,
            slot_prefix=scope_prefix,
        )
    except ProgramAccessError as exc:
        raise AdmissionDeniedError(str(exc)) from None
    except ProgramValidationError as exc:
        raise AdmissionValidationError(str(exc)) from None
    for env_name, env_place in supplied_env_placements.items():
        if env_name in env_placements and env_placements[env_name] is None:
            env_placements[env_name] = env_place
    return env_placements


async def _collect_transitive_closure(
    *, catalog: Catalog, program_store: ProgramStore, manifest: RevisionManifest,
    owner_id: str, principal_id: str, profile_catalog: ProfileCatalogPort | None,
    placement: ExecutionPlacement, scope_prefix: str,
    supplied_env_placements: Mapping[str, ExecutionPlacement | None],
    visited: set[tuple[UUID, int, str]], ops_out: list[PinnedOperationBinding],
    placements_out: dict[str, ExecutionPlacement], res_out: dict[UUID, PinnedResourceRef],
) -> None:
    env_placements = _resolve_closure_env_placements(
        manifest, principal_id=principal_id, profile_catalog=profile_catalog,
        scope_prefix=scope_prefix, supplied_env_placements=supplied_env_placements,
    )
    _check_operations_placement(
        catalog, manifest, env_placements=env_placements, principal_id=principal_id,
        profile_catalog=profile_catalog, placement=placement, scope_prefix=scope_prefix,
        ops_out=ops_out, placements_out=placements_out,
    )
    for res in manifest.resource_closure:
        res_out[res.resource_id] = res

    for child in manifest.program_bindings:
        if child.program_id is None or child.revision is None:
            continue
        child_prefix = f"{scope_prefix}{child.slot_path}->"
        key = (child.program_id, child.revision, child_prefix)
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
        try:
            parent_envs, parent_env_placements = resolve_operation_environment_scope(
                manifest, child.slot_path, root_environments=manifest.environments,
                root_env_placements=env_placements, owner_id=principal_id,
                profile_catalog=profile_catalog, scope_prefix=scope_prefix,
            )
            validate_child_environment_imports(
                slot_path=child_prefix, imports=child.environment_imports,
                parent_environments=parent_envs, child_environments=child_manifest.environments,
            )
        except ProgramAccessError as exc:
            raise AdmissionDeniedError(str(exc)) from None
        except ProgramValidationError as exc:
            raise AdmissionValidationError(str(exc)) from None
        child_supplied = {
            c_env: parent_env_placements.get(p_env)
            for c_env, p_env in child.environment_imports.items()
        }
        await _collect_transitive_closure(
            catalog=catalog, program_store=program_store, manifest=child_manifest,
            owner_id=owner_id, principal_id=principal_id, profile_catalog=profile_catalog,
            placement=placement, scope_prefix=child_prefix,
            supplied_env_placements=child_supplied, visited=visited, ops_out=ops_out,
            placements_out=placements_out, res_out=res_out,
        )


async def load_and_verify_revision_closure(
    *,
    request: AdmitExecutionRequest,
    program_owner: str,
    catalog: Catalog,
    program_store: ProgramStore,
    resource_store: ResourceStore,
    authorizer: ProgramExecutionAuthorizer | None,
    profile_catalog: ProfileCatalogPort | None = None,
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
    placements_out: dict[str, ExecutionPlacement] = {}
    res_out: dict[UUID, PinnedResourceRef] = {}
    await _collect_transitive_closure(
        catalog=catalog,
        program_store=program_store,
        manifest=manifest,
        owner_id=rev.owner_id,
        principal_id=request.principal_id,
        profile_catalog=profile_catalog,
        placement=request.placement,
        scope_prefix="",
        supplied_env_placements={},
        visited={(request.program_id, request.program_revision, "")},
        ops_out=ops_out,
        placements_out=placements_out,
        res_out=res_out,
    )
    sorted_resources = tuple(sorted(res_out.values(), key=lambda r: str(r.resource_id)))
    return VerifiedRevisionClosure(
        record=rev,
        manifest=manifest,
        all_operations=tuple(ops_out),
        all_resources=sorted_resources,
        operation_placements=placements_out,
    )


def _is_connection_backed_auth_resource(catalog: Catalog, pinned_res: PinnedResourceRef) -> bool:
    try:
        desc = catalog.resource(pinned_res.type_key)
    except UnknownDescriptorError:
        desc = None
    if desc is not None and _CONNECTION_TOKEN_HOST_PORT_KEY in desc.host_ports:
        return True
    return any(
        catalog.port_satisfies(port_key, _HTTP_AUTH_PORT_KEY) for port_key in pinned_res.provides
    )


async def resolve_and_pin_grants(
    *,
    request: AdmitExecutionRequest,
    resources: tuple[PinnedResourceRef, ...],
    program_owner: str,
    catalog: Catalog,
    resource_store: ResourceStore,
    connections: ConnectionService | None,
    allow_remote_connections: bool,
) -> tuple[PinnedConnectionGrant, ...]:
    """Resolve and pin immutable ConnectionGrants for all connection-backed auth resources."""
    grants: list[PinnedConnectionGrant] = []
    for pinned_res in sorted(resources, key=lambda r: str(r.resource_id)):
        if not _is_connection_backed_auth_resource(catalog, pinned_res):
            continue
        saved = await resource_store.get(pinned_res.resource_id)
        if saved is None or saved.owner_id != program_owner:
            raise AdmissionDeniedError(
                f"Pinned Auth Resource {pinned_res.resource_id} is missing or inaccessible"
            )
        if saved.version != pinned_res.version:
            raise AdmissionDeniedError(
                f"Auth Resource {pinned_res.resource_id} drifted "
                f"(pinned v{pinned_res.version}, current v{saved.version}); republish required"
            )
        extracted = extract_connection_requirement(saved.config)
        if extracted is None:
            continue
        req, resource_conn_id = extracted
        if request.remote_execution and not allow_remote_connections:
            raise RemoteConnectionPolicyDeniedError(
                "Remote Connection use requires Zero-Vault AttemptGateway & Egress Auth Proxy"
            )
        if connections is None:
            raise AdmissionDeniedError(
                f"ConnectionService is required to resolve {req.provider_key!r} auth grant"
            )
        if req.principal_mode is PrincipalMode.OWNER:
            if pinned_res.resource_id in request.connection_overrides:
                raise AdmissionDeniedError(
                    f"Caller cannot override OWNER auth resource {pinned_res.resource_id}"
                )
            target_principal = program_owner
            explicit_id = resource_conn_id
        else:
            target_principal = request.principal_id
            explicit_id = request.connection_overrides.get(pinned_res.resource_id)

        grant = await connections.resolve_grant(
            resource_id=pinned_res.resource_id,
            tenant_id=request.tenant_id,
            principal_id=target_principal,
            provider_key=req.provider_key,
            principal_mode=req.principal_mode,
            required_scopes=req.required_scopes,
            explicit_connection_id=explicit_id,
        )
        grants.append(grant)
    return tuple(grants)
