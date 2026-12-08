"""Run Engine adapter translating operator execution profiles into RunRequest environments (C9)."""

from collections.abc import Mapping
from pathlib import Path

import yaml
from runengine.coordination import BorrowedEnvironment, OwnedEnvironment
from runengine.coordination.environment_models import EnvironmentDeclaration
from runengine.invocation.config import (
    ExecutorConfig,
    K8sRunnerConfig,
    OpenShellPolicy,
    OpenShellRunnerConfig,
)
from runengine.invocation.environments import EnvironmentGrantRef
from runengine.invocation.profiles import ProfileTarget

from lumora.executions.domain.profile_access import ProfileAccessPolicy
from lumora.executions.profiles import (
    ExecutionProfileCatalog,
    ExecutionProfileSummary,
)
from lumora.operations.mediation import ExecutionPlacement
from lumora.sdk import (
    ImportedEnvironmentSpec,
    NamedEnvironmentSpec,
    OwnedEnvironmentSpec,
)
from lumora.services.identity.domain import Identity

_SANDBOXED_RUNNER_TYPES = frozenset({"k8s", "openshell"})


def _classify_placement(config: ExecutorConfig) -> ExecutionPlacement:
    """Classify placement strictly from concrete runner isolation (never from profile name)."""
    if config.runner_type in _SANDBOXED_RUNNER_TYPES:
        return ExecutionPlacement.SANDBOXED
    return ExecutionPlacement.TRUSTED


def _supports_retained_environments(config: ExecutorConfig) -> bool:
    if isinstance(config, K8sRunnerConfig):
        return True
    if isinstance(config, OpenShellRunnerConfig) and not config.sandbox_id:
        return True
    return False


def _describe_runner(config: ExecutorConfig) -> str:
    if isinstance(config, K8sRunnerConfig):
        return f"Kubernetes Job/Pod runner (namespace={config.namespace})"
    if isinstance(config, OpenShellRunnerConfig):
        mode = "pre-existing sandbox" if config.sandbox_id else "managed sandbox"
        return f"OpenShell {mode} runner (workspace={config.workspace})"
    return f"Run Engine {config.runner_type} runner"


def _attach_policy_file(
    name: str,
    config: ExecutorConfig,
    policy_files: Mapping[str, Path],
) -> ExecutorConfig:
    path = policy_files.get(name)
    if path is None:
        return config
    if not isinstance(config, OpenShellRunnerConfig):
        raise ValueError(f"Execution policy file for {name!r} requires an OpenShell profile")
    raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    if not isinstance(raw, Mapping):
        raise ValueError(f"Execution policy file {path} must contain a YAML mapping")
    policy = OpenShellPolicy.model_validate(dict(raw))
    return config.model_copy(update={"policy": policy})


class RunEngineProfileRegistry:
    """Authoritative Run Engine runner resolver enforcing ProfileAccessPolicy (C9)."""

    def __init__(
        self,
        *,
        catalog: ExecutionProfileCatalog,
        configs: Mapping[str, ExecutorConfig],
    ) -> None:
        self._catalog = catalog
        self._configs: dict[str, ExecutorConfig] = dict(configs)

    @classmethod
    def from_runner_configs(
        cls,
        profiles: Mapping[str, ExecutorConfig],
        *,
        default_profile: str,
        policy_files: Mapping[str, Path] | None = None,
        access_policy: ProfileAccessPolicy | None = None,
    ) -> RunEngineProfileRegistry:
        """Build registry + non-secret catalog from operator PlatformSettings runner configs."""
        files = dict(policy_files or {})
        summaries: dict[str, ExecutionProfileSummary] = {}
        resolved_configs: dict[str, ExecutorConfig] = {}
        for name, raw_cfg in sorted(profiles.items()):
            cfg = _attach_policy_file(name, raw_cfg, files)
            placement = _classify_placement(cfg)
            summaries[name] = ExecutionProfileSummary(
                name=name,
                runner_type=cfg.runner_type,
                placement=placement,
                is_default=(name == default_profile),
                supports_retained_environments=_supports_retained_environments(cfg),
                description=_describe_runner(cfg),
            )
            resolved_configs[name] = cfg
        catalog = ExecutionProfileCatalog(
            summaries,
            default_profile=default_profile,
            access_policy=access_policy,
        )
        return cls(catalog=catalog, configs=resolved_configs)

    @property
    def catalog(self) -> ExecutionProfileCatalog:
        return self._catalog

    def resolve_executor_config(
        self,
        owner: Identity | str,
        profile_name: str | None = None,
        *,
        require_retained: bool = False,
    ) -> ExecutorConfig:
        """Resolve an owner-authorized Run Engine ExecutorConfig (fail-closed)."""
        if profile_name is None:
            owner_list = self._catalog.list_for_owner(owner)
            if owner_list.default_profile is None:
                raise PermissionError(
                    "Owner has no authorized default execution profile under ProfileAccessPolicy"
                )
            chosen = owner_list.default_profile
        else:
            chosen = profile_name
        self._catalog.require_allowed(owner, chosen, require_retained=require_retained)
        return self._configs[chosen]

    def resolve_placement_executor_config(
        self,
        owner: Identity | str,
        placement_profile: str | None = None,
        *,
        requires_sandbox: bool = False,
    ) -> ExecutorConfig:
        """Resolve a concrete owner-authorized ExecutorConfig for a placement profile."""
        effective = placement_profile or ("sandboxed" if requires_sandbox else None)
        if effective is None:
            return self.resolve_executor_config(owner)
        if effective == "sandboxed":
            owner_list = self._catalog.list_for_owner(owner)
            sandboxed = [
                item
                for item in owner_list.profiles
                if item.placement is ExecutionPlacement.SANDBOXED
            ]
            if not sandboxed:
                raise PermissionError(
                    "Owner has no authorized SANDBOXED execution profile under ProfileAccessPolicy"
                )
            if owner_list.default_profile and any(
                item.name == owner_list.default_profile for item in sandboxed
            ):
                return self._configs[owner_list.default_profile]
            return self._configs[sandboxed[0].name]
        if effective == "trusted":
            if requires_sandbox:
                raise PermissionError("SANDBOXED operation cannot run on trusted placement")
            owner_list = self._catalog.list_for_owner(owner)
            trusted = [
                item
                for item in owner_list.profiles
                if item.placement is ExecutionPlacement.TRUSTED
            ]
            if not trusted:
                raise PermissionError(
                    "Owner has no authorized TRUSTED execution profile under ProfileAccessPolicy"
                )
            if owner_list.default_profile and any(
                item.name == owner_list.default_profile for item in trusted
            ):
                return self._configs[owner_list.default_profile]
            return self._configs[trusted[0].name]
        summary = self._catalog.require_allowed(owner, effective)
        if requires_sandbox and summary.placement is not ExecutionPlacement.SANDBOXED:
            raise PermissionError(
                f"Execution profile {effective!r} has placement {summary.placement.value!r}; "
                "SANDBOXED operation requires a k8s or openshell profile"
            )
        return self._configs[effective]

    def allowed_configs_for_owner(self, owner: Identity | str) -> dict[str, ExecutorConfig]:
        """Return all Run Engine ExecutorConfigs authorized for owner."""
        owner_list = self._catalog.list_for_owner(owner)
        return {item.name: self._configs[item.name] for item in owner_list.profiles}

    def build_run_request_environments(
        self,
        declared: Mapping[str, NamedEnvironmentSpec],
        *,
        owner: Identity | str,
        is_child: bool = False,
        borrowed_grants: Mapping[str, EnvironmentGrantRef] | None = None,
    ) -> dict[str, EnvironmentDeclaration]:
        """Translate Program NamedEnvironmentSpecs into RunRequest.environments declarations.

        For child runs, ImportedEnvironmentSpecs are supplied by Run Engine via
        ``ops.start_child(..., environment_imports=...)`` and MUST NOT be duplicated here.
        For root runs, ImportedEnvironmentSpecs require an explicit ``borrowed_grants`` entry.
        """
        grants = dict(borrowed_grants or {})
        out: dict[str, EnvironmentDeclaration] = {}
        for name, spec in sorted(declared.items()):
            if isinstance(spec, OwnedEnvironmentSpec):
                self.resolve_executor_config(owner, spec.profile, require_retained=True)
                out[name] = OwnedEnvironment(target=ProfileTarget(name=spec.profile))
            elif isinstance(spec, ImportedEnvironmentSpec):
                if name in grants:
                    out[name] = BorrowedEnvironment(grant=grants[name])
                elif not is_child:
                    raise ValueError(
                        f"Root Program declares imported environment {name!r} without a parent "
                        "import or borrowed grant"
                    )
        return out
