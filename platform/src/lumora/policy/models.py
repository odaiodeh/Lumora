"""Configuration and decision models for DP9 AdmissionPolicy (S-01, S-02)."""

from typing import Protocol

from pydantic import Field

from lumora.catalog import OperationDescriptor
from lumora.operations.mediation import DEFAULT_PRIVILEGED_HOST_PORTS, ExecutionPlacement
from lumora.programs.revisions.manifest import PinnedOperationBinding, RevisionManifest
from lumora.sdk import Mediation, OwnedEnvironmentSpec, PolicyPreset, SdkModel, TrustTier


class ProfilePlacementLookup(Protocol):
    """Narrow downward port resolving authoritative placement for named execution profiles."""

    def placement_for(self, profile_name: str) -> ExecutionPlacement | None: ...


def resolve_profile_placement(
    profile_name: str | None,
    profile_lookup: ProfilePlacementLookup | None,
) -> ExecutionPlacement | None:
    if profile_name is None:
        return None
    if profile_name == ExecutionPlacement.SANDBOXED.value:
        return ExecutionPlacement.SANDBOXED
    if profile_name == ExecutionPlacement.TRUSTED.value:
        return ExecutionPlacement.TRUSTED
    return profile_lookup.placement_for(profile_name) if profile_lookup is not None else None


def resolve_effective_binding_placement(
    binding: PinnedOperationBinding,
    desc: OperationDescriptor,
    *,
    manifest: RevisionManifest,
    profile_lookup: ProfilePlacementLookup | None,
    default_placement: ExecutionPlacement | None,
) -> ExecutionPlacement:
    """Resolve effective placement considering named environments and operator profiles."""
    if binding.environment is not None and "." not in binding.slot_path.split("[", 1)[0]:
        spec = manifest.environments.get(binding.environment)
        if isinstance(spec, OwnedEnvironmentSpec):
            env_place = resolve_profile_placement(spec.profile, profile_lookup)
            if env_place is not None:
                return env_place
    if binding.placement_profile is not None and binding.placement_profile not in (
        ExecutionPlacement.TRUSTED.value,
        ExecutionPlacement.SANDBOXED.value,
    ):
        prof_place = resolve_profile_placement(binding.placement_profile, profile_lookup)
        if prof_place is not None:
            return prof_place
    if default_placement is not None:
        return default_placement
    prof_place = resolve_profile_placement(binding.placement_profile, profile_lookup)
    if prof_place is not None:
        return prof_place
    if binding.placement_profile is None and (
        desc.mediation is Mediation.NONE
        or binding.mediation is Mediation.NONE
        or desc.trust_tier is TrustTier.UNTRUSTED_SANDBOX
    ):
        return ExecutionPlacement.SANDBOXED
    return ExecutionPlacement.TRUSTED


class PolicyConfig(SdkModel):
    """Operator-configured AdmissionPolicy guardrails merged with Plugin.policy_presets."""

    trusted_issuers_by_namespace: dict[str, tuple[str, ...]] = Field(default_factory=dict)
    privileged_host_ports: tuple[str, ...] = tuple(sorted(DEFAULT_PRIVILEGED_HOST_PORTS))
    extra_presets: tuple[PolicyPreset, ...] = ()
    allow_remote_connections_via_proxy: bool = True
    deny_raw_oauth_export_in_sandbox: bool = True


class PolicyDecision(SdkModel):
    """Structured outcome of an AdmissionPolicy evaluation."""

    allowed: bool
    policy_digest: str = Field(pattern=r"^[a-f0-9]{64}$")
    evaluated_presets: int = Field(ge=0)
    reason: str = ""
