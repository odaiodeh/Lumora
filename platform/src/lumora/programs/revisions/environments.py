"""Pure Publish/Admission/Gateway named-environment & placement resolution (DP6)."""

from collections.abc import Awaitable, Callable, Mapping
from typing import Any, Protocol
from uuid import UUID

from pydantic import BaseModel, ValidationError

from lumora.catalog import Catalog, OperationDescriptor
from lumora.operations import ExecutionPlacement, MediationGate
from lumora.programs.errors import ProgramAccessError, ProgramValidationError
from lumora.programs.revisions.manifest import RevisionManifest
from lumora.sdk import (
    EffectiveShape,
    ImportedEnvironmentSpec,
    Mediation,
    NamedEnvironmentSpec,
    OperationBinding,
    OwnedEnvironmentSpec,
    TrustTier,
    validate_environment_name,
)


class ProfileCatalogPort(Protocol):
    """Narrow downward port validating owner execution-profile grants & placement (DP6)."""

    def require_allowed(
        self,
        owner: str,
        profile_name: str,
        *,
        require_retained: bool = False,
    ) -> Any: ...

    def list_for_owner(self, owner: str) -> Any: ...

    def placement_for(self, profile_name: str) -> ExecutionPlacement | None: ...


def _parse_environment_spec(raw: Any) -> NamedEnvironmentSpec:
    if isinstance(raw, (OwnedEnvironmentSpec, ImportedEnvironmentSpec)):
        return raw
    if isinstance(raw, Mapping):
        kind = raw.get("kind")
        if kind == "owned":
            return OwnedEnvironmentSpec.model_validate(dict(raw))
        if kind == "imported":
            return ImportedEnvironmentSpec.model_validate(dict(raw))
    raise ProgramValidationError(
        f"Invalid environment spec {raw!r}: expected kind 'owned' or 'imported'"
    )


def extract_declared_environments(config_model: BaseModel) -> dict[str, NamedEnvironmentSpec]:
    """Extract validated named-environment declarations from any visual or Python coordinator."""
    raw = getattr(config_model, "environments", None)
    if not raw:
        return {}
    if not isinstance(raw, Mapping):
        raise ProgramValidationError("Coordinator 'environments' field must be a mapping")
    validated: dict[str, NamedEnvironmentSpec] = {}
    for name, raw_spec in raw.items():
        try:
            env_name = validate_environment_name(str(name))
            validated[env_name] = _parse_environment_spec(raw_spec)
        except (ValidationError, ValueError) as exc:
            raise ProgramValidationError(f"Invalid environment {name!r}: {exc}") from None
    return validated


def validate_declared_environments(
    declared: Mapping[str, NamedEnvironmentSpec],
    *,
    owner_id: str,
    profile_catalog: ProfileCatalogPort | None,
    slot_prefix: str,
) -> dict[str, ExecutionPlacement | None]:
    """Validate owned profile grants and return known placements per declared environment."""
    placements: dict[str, ExecutionPlacement | None] = {}
    for name, spec in sorted(declared.items()):
        if isinstance(spec, OwnedEnvironmentSpec):
            if profile_catalog is not None:
                try:
                    summary = profile_catalog.require_allowed(
                        owner_id, spec.profile, require_retained=True
                    )
                except PermissionError as exc:
                    raise ProgramAccessError(str(exc)) from None
                except (KeyError, ValueError) as exc:
                    raise ProgramValidationError(
                        f"Environment {name!r} at {slot_prefix or 'root'}: {exc}"
                    ) from None
                placements[name] = summary.placement
            else:
                placements[name] = (
                    ExecutionPlacement.SANDBOXED
                    if spec.profile == ExecutionPlacement.SANDBOXED.value
                    else None
                )
        else:
            placements[name] = None
    return placements


def _resolve_profile_grant(
    profile_name: str,
    *,
    owner_id: str,
    slot_path: str,
    operation_key: str,
    profile_catalog: ProfileCatalogPort | None,
) -> ExecutionPlacement:
    """Resolve placement from an authorized concrete profile (fail-closed when catalog present)."""
    if profile_catalog is None:
        if profile_name in (ExecutionPlacement.TRUSTED.value, ExecutionPlacement.SANDBOXED.value):
            return ExecutionPlacement(profile_name)
        return ExecutionPlacement.TRUSTED

    # If a concrete profile with this exact name exists, require owner grant & use its placement.
    if profile_catalog.placement_for(profile_name) is not None:
        try:
            summary = profile_catalog.require_allowed(owner_id, profile_name)
        except PermissionError as exc:
            raise ProgramAccessError(str(exc)) from None
        except (KeyError, ValueError) as exc:
            raise ProgramValidationError(
                f"Operation {operation_key!r} at {slot_path!r}: {exc}"
            ) from None
        return summary.placement

    # Placement class literal ('sandboxed' / 'trusted') requires an authorized concrete executor.
    if profile_name in (ExecutionPlacement.TRUSTED.value, ExecutionPlacement.SANDBOXED.value):
        desired = ExecutionPlacement(profile_name)
        owner_profiles = profile_catalog.list_for_owner(owner_id).profiles
        if any(p.placement is desired for p in owner_profiles):
            return desired
        raise ProgramAccessError(
            f"Operation {operation_key!r} at {slot_path!r} requests {desired.value!r} placement, "
            f"but owner {owner_id!r} has no authorized concrete {desired.value!r} execution profile"
        )

    raise ProgramValidationError(
        f"Operation {operation_key!r} at {slot_path!r} references unknown execution profile "
        f"{profile_name!r}"
    )


def resolve_operation_publish_placement(
    binding: OperationBinding,
    desc: OperationDescriptor,
    *,
    slot_path: str,
    owner_id: str,
    declared_environments: Mapping[str, NamedEnvironmentSpec],
    env_placements: Mapping[str, ExecutionPlacement | None],
    profile_catalog: ProfileCatalogPort | None,
    mediation_gate: MediationGate,
) -> ExecutionPlacement:
    """Resolve authoritative placement for an OperationBinding and enforce profile/env rules."""
    if binding.environment is not None:
        if binding.environment not in declared_environments:
            raise ProgramValidationError(
                f"Operation {binding.operation_key!r} at {slot_path!r} targets undeclared "
                f"environment {binding.environment!r}"
            )
        env_place = env_placements.get(binding.environment)
        if env_place is not None:
            return env_place
        if binding.placement_profile == ExecutionPlacement.SANDBOXED.value or (
            mediation_gate.requires_sandbox(desc) and binding.placement_profile is None
        ):
            return ExecutionPlacement.SANDBOXED
        return ExecutionPlacement.TRUSTED

    if binding.placement_profile is None:
        if mediation_gate.requires_sandbox(desc):
            return _resolve_profile_grant(
                ExecutionPlacement.SANDBOXED.value,
                owner_id=owner_id,
                slot_path=slot_path,
                operation_key=binding.operation_key,
                profile_catalog=profile_catalog,
            )
        return ExecutionPlacement.TRUSTED

    return _resolve_profile_grant(
        binding.placement_profile,
        owner_id=owner_id,
        slot_path=slot_path,
        operation_key=binding.operation_key,
        profile_catalog=profile_catalog,
    )


def _default_profile_is_sandboxed(
    profile_catalog: ProfileCatalogPort | None, owner_id: str
) -> bool:
    if profile_catalog is None:
        return False
    owner_list = profile_catalog.list_for_owner(owner_id)
    default_name = owner_list.default_profile
    if default_name is None:
        return False
    return any(
        item.name == default_name and item.placement is ExecutionPlacement.SANDBOXED
        for item in owner_list.profiles
    )


def resolve_pinned_operation_placement(
    *,
    operation_key: str,
    slot_path: str,
    environment: str | None,
    placement_profile: str | None,
    desc: OperationDescriptor,
    declared_environments: Mapping[str, NamedEnvironmentSpec],
    env_placements: Mapping[str, ExecutionPlacement | None],
    owner_id: str,
    profile_catalog: ProfileCatalogPort | None,
    admission_placement: ExecutionPlacement | None = None,
) -> ExecutionPlacement:
    """Single source of truth resolving effective placement for a pinned operation occurrence."""
    if environment is not None:
        if environment not in declared_environments:
            raise ProgramValidationError(
                f"Pinned operation {operation_key!r} at {slot_path!r} targets undeclared "
                f"environment {environment!r}"
            )
        env_place = env_placements.get(environment)
        if env_place is not None:
            return env_place
        if admission_placement is not None:
            return admission_placement
        raise ProgramValidationError(
            f"Pinned operation {operation_key!r} at {slot_path!r} targets unbound imported "
            f"environment {environment!r}"
        )

    if placement_profile is not None:
        if placement_profile in (
            ExecutionPlacement.TRUSTED.value,
            ExecutionPlacement.SANDBOXED.value,
        ):
            desired = ExecutionPlacement(placement_profile)
            if profile_catalog is not None:
                _resolve_profile_grant(
                    placement_profile,
                    owner_id=owner_id,
                    slot_path=slot_path,
                    operation_key=operation_key,
                    profile_catalog=profile_catalog,
                )
            return admission_placement if admission_placement is not None else desired
        return _resolve_profile_grant(
            placement_profile,
            owner_id=owner_id,
            slot_path=slot_path,
            operation_key=operation_key,
            profile_catalog=profile_catalog,
        )

    if admission_placement is ExecutionPlacement.SANDBOXED:
        return ExecutionPlacement.SANDBOXED
    if _default_profile_is_sandboxed(profile_catalog, owner_id):
        return ExecutionPlacement.SANDBOXED
    if admission_placement is not None:
        return admission_placement
    if desc.mediation is Mediation.NONE or desc.trust_tier is TrustTier.UNTRUSTED_SANDBOX:
        return ExecutionPlacement.SANDBOXED
    return ExecutionPlacement.TRUSTED


def resolve_operation_environment_scope(
    manifest: RevisionManifest,
    local_slot: str,
    *,
    root_environments: Mapping[str, NamedEnvironmentSpec],
    root_env_placements: Mapping[str, ExecutionPlacement | None],
    owner_id: str,
    profile_catalog: ProfileCatalogPort | None,
    scope_prefix: str = "",
) -> tuple[dict[str, NamedEnvironmentSpec], dict[str, ExecutionPlacement | None]]:
    """Resolve effective declared environments and placements for a root or inline slot."""
    cur_envs: dict[str, NamedEnvironmentSpec] = dict(root_environments)
    cur_placements: dict[str, ExecutionPlacement | None] = dict(root_env_placements)
    enclosing = sorted(
        (
            pb
            for pb in manifest.program_bindings
            if pb.inline_coordinator_key is not None
            and local_slot.startswith(f"{pb.slot_path}.inline.")
        ),
        key=lambda pb: len(pb.slot_path),
    )
    for pb in enclosing:
        validate_child_environment_imports(
            slot_path=f"{scope_prefix}{pb.slot_path}",
            imports=pb.environment_imports,
            parent_environments=cur_envs,
            child_environments=pb.inline_environments,
        )
        next_placements = validate_declared_environments(
            pb.inline_environments,
            owner_id=owner_id,
            profile_catalog=profile_catalog,
            slot_prefix=f"{scope_prefix}{pb.slot_path}.inline",
        )
        next_envs: dict[str, NamedEnvironmentSpec] = dict(pb.inline_environments)
        for child_env, parent_env in pb.environment_imports.items():
            if child_env in next_placements and next_placements[child_env] is None:
                next_placements[child_env] = cur_placements.get(parent_env)
            if parent_env in cur_envs:
                next_envs[child_env] = cur_envs[parent_env]
        cur_envs, cur_placements = next_envs, next_placements
    return cur_envs, cur_placements


def validate_child_environment_imports(
    *,
    slot_path: str,
    imports: Mapping[str, str],
    parent_environments: Mapping[str, NamedEnvironmentSpec],
    child_environments: Mapping[str, NamedEnvironmentSpec],
) -> None:
    """Enforce explicit parent->child environment_imports completeness and declared imports."""
    for child_env, parent_env in sorted(imports.items()):
        if parent_env not in parent_environments:
            raise ProgramValidationError(
                f"Child binding at {slot_path!r} imports undeclared parent environment "
                f"{parent_env!r} as {child_env!r}"
            )
        child_spec = child_environments.get(child_env)
        if child_spec is None:
            raise ProgramValidationError(
                f"Child binding at {slot_path!r} imports {child_env!r}, which is not declared "
                "as an imported environment by the child Program"
            )
        if isinstance(child_spec, OwnedEnvironmentSpec):
            raise ProgramValidationError(
                f"Child binding at {slot_path!r} cannot import {child_env!r}: "
                "child already declares an owned environment with that name"
            )
    for child_env, spec in sorted(child_environments.items()):
        if isinstance(spec, ImportedEnvironmentSpec) and child_env not in imports:
            raise ProgramValidationError(
                f"Child binding at {slot_path!r} must provide environment_imports mapping "
                f"for child's imported environment {child_env!r}"
            )


async def validate_pinned_child_placements(
    child_manifest: Any,
    *,
    catalog: Catalog,
    load_child_manifest: Callable[[UUID, int], Awaitable[Any]],
    owner_id: str,
    slot_prefix: str,
    supplied_placements: Mapping[str, ExecutionPlacement | None],
    profile_catalog: ProfileCatalogPort | None,
    mediation_gate: MediationGate,
    visited: frozenset[tuple[UUID, int]],
) -> None:
    """Recursively verify every pinned child operation against supplying parent environments."""
    child_env_placements = validate_declared_environments(
        child_manifest.environments,
        owner_id=owner_id,
        profile_catalog=profile_catalog,
        slot_prefix=slot_prefix,
    )
    for env_name, place in supplied_placements.items():
        if env_name in child_env_placements and child_env_placements[env_name] is None:
            child_env_placements[env_name] = place
    for op in child_manifest.operation_bindings:
        desc = catalog.operation(op.operation_key)
        eff_place = resolve_pinned_operation_placement(
            operation_key=op.operation_key,
            slot_path=f"{slot_prefix}.{op.slot_path}",
            environment=op.environment,
            placement_profile=op.placement_profile,
            desc=desc,
            declared_environments=child_manifest.environments,
            env_placements=child_env_placements,
            owner_id=owner_id,
            profile_catalog=profile_catalog,
        )
        mediation_gate.check(
            desc,
            EffectiveShape(contract_key=op.effective_contract, input_schema={}, output_schema={}),
            placement=eff_place,
        )
    for nested in child_manifest.program_bindings:
        if nested.program_id is None or nested.revision is None:
            continue
        key = (nested.program_id, nested.revision)
        if key in visited:
            continue
        nested_manifest = await load_child_manifest(nested.program_id, nested.revision)
        nested_supplied = {
            c_env: child_env_placements.get(p_env)
            for c_env, p_env in nested.environment_imports.items()
        }
        await validate_pinned_child_placements(
            nested_manifest,
            catalog=catalog,
            load_child_manifest=load_child_manifest,
            owner_id=owner_id,
            slot_prefix=f"{slot_prefix}.{nested.slot_path}",
            supplied_placements=nested_supplied,
            profile_catalog=profile_catalog,
            mediation_gate=mediation_gate,
            visited=visited | {key},
        )
