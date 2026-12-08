"""Run Engine adapter helpers for named environments and opaque ProfileTarget resolution (C9)."""

import asyncio
import json
from collections.abc import Callable, Collection, Mapping
from contextlib import suppress
from typing import Any

from pydantic import BaseModel, JsonValue, ValidationError
from runengine.coordination import EnvironmentTarget, OwnedEnvironment, RunRequest
from runengine.coordination.ports import CoordinationOperations
from runengine.coordination.targets import ExecutionTarget
from runengine.invocation.config import ExecutorConfig
from runengine.invocation.models import InvocationRequest
from runengine.invocation.profiles import ProfileTarget

from lumora.programs.adapters.run_engine_support import (
    AdmittedRunLifecycle,
    PinnedChildRevision,
    PinnedOperationDelivery,
)
from lumora.programs.errors import ProgramAccessError, ProgramValidationError
from lumora.programs.occurrences import StepOccurrenceStatus
from lumora.sdk import (
    CallBinding,
    ImportedEnvironmentSpec,
    NamedEnvironmentSpec,
    OperationBinding,
    OwnedEnvironmentSpec,
    ProgramBinding,
    ProgramCallOptions,
    ReconcileOutcome,
    ReconcileResult,
    Slot,
    validate_environment_name,
)


def make_direct_reconcile_fn(
    ops: CoordinationOperations,
    worker: Callable[..., Any],
    *,
    call_key: str,
    worker_kwargs: dict[str, JsonValue],
    target: ExecutionTarget | None,
) -> Callable[[int], Any]:
    """Build a direct Run Engine reconcile worker callback for non-admitted local runs."""

    async def _reconcile(attempt: int) -> ReconcileResult:
        req = InvocationRequest.create(
            worker,
            invocation_id=f"{ops.run_id}:{call_key}:reconcile:{attempt}",
            kwargs={**worker_kwargs, "attempt": attempt},
            max_attempts=1,
        )
        outcome = await ops.execute(req, target=target)
        if not outcome.success:
            msg = outcome.failure.message if outcome.failure else "Reconcile worker failed"
            return ReconcileResult(outcome=ReconcileOutcome.STILL_UNKNOWN, message=msg)
        val = outcome.value
        return val if isinstance(val, ReconcileResult) else ReconcileResult.model_validate(val)

    return _reconcile


async def start_child_compensated(
    ops: CoordinationOperations,
    req_or_factory: RunRequest | Callable[[], RunRequest],
    *,
    child_wf_id: str,
    call_key: str,
    occ_key: str,
    env_imports: Mapping[str, str],
    admitted_lifecycle: AdmittedRunLifecycle | None,
) -> Any:
    """Start child coordination and compensate pre-start lifecycle registration on failure."""
    try:
        req = req_or_factory() if callable(req_or_factory) else req_or_factory
        return await ops.start_child(req, key=call_key, environment_imports=env_imports or None)
    except BaseException as exc:
        if admitted_lifecycle is not None:
            status = (
                StepOccurrenceStatus.CANCELLED
                if isinstance(exc, asyncio.CancelledError)
                else StepOccurrenceStatus.FAILED
            )
            with suppress(BaseException):
                await asyncio.shield(
                    admitted_lifecycle.after_finish_child(
                        ops,
                        child_workflow_id=child_wf_id,
                        call_key=call_key,
                        occ_key=occ_key,
                        status=status,
                        error_message=str(exc)[:512] or type(exc).__name__,
                    )
                )
        raise


def _binding_signature(binding: CallBinding) -> str:
    return json.dumps(
        binding.model_dump(mode="json"),
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )


def index_runtime_binding_slots(
    value: Any, *, prefix: str = ""
) -> tuple[dict[int, str], dict[str, list[str]]]:
    """Index binding object identity and canonical signature -> slot_path for any coordinator."""
    by_id: dict[int, str] = {}
    by_sig: dict[str, list[str]] = {}

    def _walk(node: Any, cur_prefix: str) -> None:
        if isinstance(node, Slot):
            binding = node.binding
            by_id[id(binding)] = cur_prefix
            by_sig.setdefault(_binding_signature(binding), []).append(cur_prefix)
            return
        if isinstance(node, (OperationBinding, ProgramBinding)):
            by_id[id(node)] = cur_prefix
            by_sig.setdefault(_binding_signature(node), []).append(cur_prefix)
            return
        if isinstance(node, BaseModel):
            for field_name in type(node).model_fields:
                child_path = f"{cur_prefix}.{field_name}" if cur_prefix else field_name
                _walk(getattr(node, field_name), child_path)
            return
        if isinstance(node, Mapping):
            for k, v in node.items():
                child_path = f"{cur_prefix}.{k}" if cur_prefix else str(k)
                _walk(v, child_path)
            return
        if isinstance(node, (list, tuple)):
            for idx, item in enumerate(node):
                _walk(item, f"{cur_prefix}[{idx}]")

    _walk(value, prefix)
    return by_id, by_sig


def resolve_runtime_binding_slot(
    binding: CallBinding,
    *,
    by_id: Mapping[int, str],
    by_sig: Mapping[str, list[str]],
) -> str | None:
    """Resolve exact local slot_path for a binding invoked by a Graph or Python coordinator."""
    found = by_id.get(id(binding))
    if found is not None:
        return found
    matches = by_sig.get(_binding_signature(binding), [])
    return matches[0] if len(matches) == 1 else None

_SANDBOXED_RUNNER_TYPES = frozenset({"k8s", "openshell"})


def _is_sandboxed_executor(cfg: ExecutorConfig | None) -> bool:
    return cfg is not None and cfg.runner_type in _SANDBOXED_RUNNER_TYPES


def parse_declared_environments(
    config: Mapping[str, JsonValue] | None,
) -> dict[str, NamedEnvironmentSpec]:
    """Parse optional 'environments' mapping from a coordinator configuration."""
    if not isinstance(config, Mapping):
        return {}
    raw = config.get("environments")
    if not isinstance(raw, Mapping):
        return {}
    out: dict[str, NamedEnvironmentSpec] = {}
    for name, raw_spec in raw.items():
        if not isinstance(raw_spec, Mapping):
            raise ProgramValidationError(f"Environment {name!r} declaration must be an object")
        try:
            env_name = validate_environment_name(str(name))
            kind = raw_spec.get("kind")
            if kind == "owned":
                out[env_name] = OwnedEnvironmentSpec.model_validate(dict(raw_spec))
            elif kind == "imported":
                out[env_name] = ImportedEnvironmentSpec.model_validate(dict(raw_spec))
            else:
                raise ProgramValidationError(
                    f"Environment {env_name!r} has unsupported kind {kind!r}"
                )
        except (ValidationError, ValueError) as exc:
            raise ProgramValidationError(f"Invalid environment {name!r}: {exc}") from None
    return out


def build_child_run_input(
    *,
    coordinator_key: str,
    config: Mapping[str, JsonValue],
    input_data: Mapping[str, JsonValue],
    root_execution_id: str,
    parent_execution_id: str,
    admission_id: str | None,
    placement: str,
    budget_chain: object,
    owner_id: str,
    pinned_revisions: Mapping[str, PinnedChildRevision],
    pinned_delivery: Mapping[str, PinnedOperationDelivery],
    allowed_profile_names: tuple[str, ...] = (),
    sandboxed_profile_names: tuple[str, ...] = (),
) -> dict[str, JsonValue]:
    """Build non-secret JSON payload for Run Engine child coordination (zero runner configs)."""
    return {
        "coordinator_key": coordinator_key,
        "config": dict(config),
        "input_data": dict(input_data),
        "root_execution_id": root_execution_id,
        "parent_execution_id": parent_execution_id,
        "admission_id": admission_id,
        "placement": placement,
        "budget_chain": (
            budget_chain.model_dump(mode="json") if hasattr(budget_chain, "model_dump") else None
        ),
        "owner_id": owner_id,
        "pinned_revisions": {
            k: {
                "coordinator_key": v.coordinator_key,
                "config": v.config,
                "owner_id": v.owner_id,
            }
            for k, v in pinned_revisions.items()
        },
        "pinned_operation_delivery": {
            k: {
                "effects": v.effects.value,
                "supports_reconcile": v.supports_reconcile,
            }
            for k, v in pinned_delivery.items()
        },
        "allowed_profile_names": list(allowed_profile_names),
        "sandboxed_profile_names": list(sandboxed_profile_names),
    }


def _resolve_environment_target(
    *,
    env_name: str,
    operation_key: str,
    declared_environments: Mapping[str, NamedEnvironmentSpec],
    allowed_profile_names: Collection[str],
    sandboxed_profile_names: Collection[str],
    requires_sandbox: bool,
) -> EnvironmentTarget:
    spec = declared_environments.get(env_name)
    if spec is None:
        raise ProgramValidationError(
            f"Operation {operation_key!r} targets undeclared environment {env_name!r}"
        )
    if isinstance(spec, OwnedEnvironmentSpec) and allowed_profile_names:
        if spec.profile not in allowed_profile_names:
            raise ProgramAccessError(
                f"Environment {env_name!r} references unauthorized profile {spec.profile!r}"
            )
        if requires_sandbox and spec.profile not in sandboxed_profile_names:
            raise ProgramAccessError(
                f"Operation {operation_key!r} requires SANDBOXED environment, "
                f"but {env_name!r} ({spec.profile!r}) is not sandboxed"
            )
    return EnvironmentTarget(name=env_name)


def _resolve_opaque_profile_target(
    *,
    profile_name: str | None,
    operation_key: str,
    allowed_profile_names: Collection[str],
    sandboxed_profile_names: Collection[str],
    requires_sandbox: bool,
) -> ProfileTarget | None:
    allowed = tuple(sorted(allowed_profile_names))
    sandboxed = tuple(sorted(sandboxed_profile_names))
    trusted = tuple(p for p in allowed if p not in sandboxed_profile_names)
    if profile_name is None:
        if requires_sandbox:
            if not sandboxed:
                raise ProgramAccessError(
                    f"Operation {operation_key!r} requires a SANDBOXED executor, "
                    "but no authorized Kubernetes or OpenShell profile is available"
                )
            return ProfileTarget(name=sandboxed[0])
        return None
    if profile_name == "sandboxed":
        if not sandboxed:
            raise ProgramAccessError(
                f"Operation {operation_key!r} requires a SANDBOXED executor, "
                "but no authorized Kubernetes or OpenShell profile is available"
            )
        return ProfileTarget(name=sandboxed[0])
    if profile_name == "trusted":
        if requires_sandbox:
            raise ProgramAccessError(
                f"Operation {operation_key!r} requires SANDBOXED placement (S-01)"
            )
        if trusted:
            return ProfileTarget(name=trusted[0])
        if not allowed:
            return None
        raise ProgramAccessError(
            f"Operation {operation_key!r} requested trusted placement, "
            "but no authorized trusted execution profile is available"
        )
    if profile_name not in allowed:
        raise ProgramAccessError(
            f"Operation {operation_key!r} references unknown or unauthorized "
            f"placement_profile {profile_name!r}"
        )
    if requires_sandbox and profile_name not in sandboxed_profile_names:
        raise ProgramAccessError(
            f"Operation {operation_key!r} requires SANDBOXED placement, not {profile_name!r}"
        )
    return ProfileTarget(name=profile_name)


def resolve_execution_target(
    *,
    binding: OperationBinding,
    options: ProgramCallOptions | None,
    declared_environments: Mapping[str, NamedEnvironmentSpec],
    default_target: ExecutorConfig | None = None,
    requires_sandbox: bool = False,
    allowed_profile_names: Collection[str] = (),
    sandboxed_profile_names: Collection[str] = (),
    admitted_mode: bool = False,
) -> ExecutionTarget | None:
    """Resolve an opaque Run Engine ExecutionTarget (EnvironmentTarget or ProfileTarget, RE-11)."""
    env_name = (options.environment if options and options.environment else None) or (
        binding.environment
    )
    if env_name is not None:
        return _resolve_environment_target(
            env_name=env_name,
            operation_key=binding.operation_key,
            declared_environments=declared_environments,
            allowed_profile_names=allowed_profile_names,
            sandboxed_profile_names=sandboxed_profile_names,
            requires_sandbox=requires_sandbox,
        )
    if admitted_mode:
        _resolve_opaque_profile_target(
            profile_name=binding.placement_profile,
            operation_key=binding.operation_key,
            allowed_profile_names=allowed_profile_names,
            sandboxed_profile_names=sandboxed_profile_names,
            requires_sandbox=requires_sandbox,
        )
        return None
    if allowed_profile_names:
        return _resolve_opaque_profile_target(
            profile_name=binding.placement_profile,
            operation_key=binding.operation_key,
            allowed_profile_names=allowed_profile_names,
            sandboxed_profile_names=sandboxed_profile_names,
            requires_sandbox=requires_sandbox,
        )
    if binding.placement_profile is not None:
        if binding.placement_profile == "trusted" and not requires_sandbox:
            return default_target
        raise ProgramAccessError(
            f"Operation {binding.operation_key!r} references unknown or unauthorized "
            f"placement_profile {binding.placement_profile!r}"
        )
    if requires_sandbox and not _is_sandboxed_executor(default_target):
        raise ProgramAccessError(
            f"Operation {binding.operation_key!r} requires a SANDBOXED executor, "
            "but no authorized Kubernetes or OpenShell profile is available"
        )
    return default_target


def build_child_run_environments(
    *,
    child_config: Mapping[str, JsonValue],
    environment_imports: Mapping[str, str],
    parent_environments: Mapping[str, NamedEnvironmentSpec],
    allowed_profile_names: Collection[str] = (),
) -> tuple[dict[str, OwnedEnvironment], dict[str, str]]:
    """Validate child environment_imports and emit strictly opaque RE-11 ProfileTarget envs."""
    child_declared = parse_declared_environments(child_config)
    imports = dict(environment_imports)
    for child_env, parent_env in sorted(imports.items()):
        if parent_environments and parent_env not in parent_environments:
            raise ProgramValidationError(
                f"Child environment_imports references undeclared parent environment "
                f"{parent_env!r} as {child_env!r}"
            )
        if child_env not in child_declared or not isinstance(
            child_declared[child_env], ImportedEnvironmentSpec
        ):
            raise ProgramValidationError(
                f"Child environment_imports target {child_env!r} must be a declared imported slot"
            )
    owned: dict[str, OwnedEnvironment] = {}
    for name, spec in sorted(child_declared.items()):
        if isinstance(spec, OwnedEnvironmentSpec):
            if spec.profile not in allowed_profile_names:
                raise ProgramAccessError(
                    f"Child owned environment {name!r} references unavailable or unauthorized "
                    f"profile {spec.profile!r}"
                )
            owned[name] = OwnedEnvironment(target=ProfileTarget(name=spec.profile))
        elif isinstance(spec, ImportedEnvironmentSpec):
            if name not in imports:
                raise ProgramValidationError(
                    f"Child program requires imported environment {name!r} in environment_imports"
                )
    return owned, imports


def resolve_pinned_child_binding(
    binding: ProgramBinding,
    *,
    pinned_revisions: Mapping[str, PinnedChildRevision],
    owner_id: str,
) -> tuple[str, dict[str, JsonValue], str, bool]:
    """Resolve an inline or owner-verified pinned child ProgramBinding."""
    if binding.inline_coordinator_key is not None and binding.inline_config is not None:
        return (
            binding.inline_coordinator_key,
            dict(binding.inline_config),
            binding.inline_coordinator_key,
            True,
        )
    assert binding.program_id is not None and binding.revision is not None
    rev_key = f"{binding.program_id}@{binding.revision}"
    pinned = pinned_revisions.get(rev_key)
    if pinned is None:
        raise ProgramValidationError(
            f"Pinned child revision {rev_key!r} is missing from manifest closure"
        )
    if pinned.owner_id != owner_id:
        raise ProgramAccessError(f"Pinned child revision {rev_key!r} belongs to another owner")
    return pinned.coordinator_key, dict(pinned.config), rev_key, False
