"""Pure execution-profile catalog and owner ProfileAccessPolicy evaluation (C9)."""

from collections.abc import Mapping

from pydantic import Field

from lumora.executions.domain.profile_access import ProfileAccessPolicy, ProfileGrant
from lumora.models import Model
from lumora.operations.mediation import ExecutionPlacement
from lumora.services.identity.domain import Identity, resolve_identity


class ExecutionProfileNotFoundError(KeyError):
    """Raised when a requested execution profile is not configured."""


class ExecutionProfileAccessError(PermissionError):
    """Raised when an owner is not authorized to use a configured execution profile."""


class ExecutionProfileSummary(Model):
    """Non-secret operator execution profile descriptor exposed to API/UI/Policy."""

    name: str = Field(min_length=1, max_length=128)
    runner_type: str = Field(min_length=1, max_length=64)
    placement: ExecutionPlacement
    is_default: bool = False
    supports_retained_environments: bool = True
    description: str = Field(default="", max_length=512)


class ExecutionProfileList(Model):
    """Owner-scoped list of approved execution profiles returned by GET /api/execution-profiles."""

    default_profile: str | None = None
    profiles: tuple[ExecutionProfileSummary, ...] = ()


def parse_owner_identity(owner: Identity | str) -> Identity:
    """Convert either a domain Identity or canonical '<kind>:<id>' owner string to Identity."""
    if isinstance(owner, Identity):
        return owner
    if ":" in owner:
        kind, ident = owner.split(":", 1)
        if kind in ("user", "team") and ident:
            return resolve_identity(ident, kind)
    return Identity.user(owner)


class ExecutionProfileCatalog:
    """Non-secret registry of operator execution profiles gated by ProfileAccessPolicy."""

    def __init__(
        self,
        profiles: Mapping[str, ExecutionProfileSummary],
        *,
        default_profile: str,
        access_policy: ProfileAccessPolicy | None = None,
    ) -> None:
        if default_profile not in profiles:
            raise ValueError(f"Default execution profile {default_profile!r} is not configured")
        if access_policy is not None:
            self._validate_policy_profiles(access_policy, profiles)
        self._profiles: dict[str, ExecutionProfileSummary] = dict(profiles)
        self._default_profile = default_profile
        self._access_policy = access_policy

    @staticmethod
    def _validate_policy_profiles(
        policy: ProfileAccessPolicy,
        profiles: Mapping[str, ExecutionProfileSummary],
    ) -> None:
        grants: list[ProfileGrant] = []
        if policy.default is not None:
            grants.append(policy.default)
        for rule in policy.owners:
            if rule.grant is not None:
                grants.append(rule.grant)
        for grant in grants:
            unknown = [p for p in grant.profiles if p not in profiles]
            if unknown:
                raise ValueError(
                    f"ProfileAccessPolicy references unconfigured profile(s): {unknown!r}"
                )

    @property
    def default_profile(self) -> str:
        return self._default_profile

    def all_profiles(self) -> Mapping[str, ExecutionProfileSummary]:
        return dict(self._profiles)

    def placement_for(self, profile_name: str) -> ExecutionPlacement | None:
        """Return authoritative ExecutionPlacement for a configured profile, or None if unknown."""
        summary = self._profiles.get(profile_name)
        return summary.placement if summary is not None else None

    def _resolve_grant(self, owner: Identity) -> tuple[tuple[str, ...], str | None]:
        if self._access_policy is None:
            return tuple(sorted(self._profiles)), self._default_profile
        for rule in self._access_policy.owners:
            if rule.owner.type == owner.type and rule.owner.id == owner.id:
                if rule.grant is None:
                    return (), None
                return rule.grant.profiles, rule.grant.default_profile
        if self._access_policy.default is None:
            return (), None
        return self._access_policy.default.profiles, self._access_policy.default.default_profile

    def list_for_owner(self, owner: Identity | str) -> ExecutionProfileList:
        """Return the approved non-secret execution profiles visible to owner (fail-closed)."""
        ident = parse_owner_identity(owner)
        allowed_names, owner_default = self._resolve_grant(ident)
        summaries = tuple(
            self._profiles[name].model_copy(update={"is_default": name == owner_default})
            for name in allowed_names
            if name in self._profiles
        )
        return ExecutionProfileList(default_profile=owner_default, profiles=summaries)

    def require_allowed(
        self,
        owner: Identity | str,
        profile_name: str,
        *,
        require_retained: bool = False,
    ) -> ExecutionProfileSummary:
        """Verify profile exists, is granted to owner, and supports retained envs if requested."""
        if profile_name not in self._profiles:
            raise ExecutionProfileNotFoundError(
                f"Execution profile {profile_name!r} is not configured"
            )
        ident = parse_owner_identity(owner)
        allowed_names, _ = self._resolve_grant(ident)
        if profile_name not in allowed_names:
            raise ExecutionProfileAccessError(
                f"Owner {ident.type.value}:{ident.id} is not authorized to use execution "
                f"profile {profile_name!r}"
            )
        summary = self._profiles[profile_name]
        if require_retained and not summary.supports_retained_environments:
            raise ValueError(
                f"Execution profile {profile_name!r} does not support owned retained environments"
            )
        return summary
