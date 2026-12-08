"""Shared closure resolution, phase classification, budget scoping & occurrence logging (DP9)."""

import asyncio
import hashlib
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal

from pydantic import JsonValue
from runengine.core.enums import DispatchPhase as EngineDispatchPhase
from runengine.invocation.config import ExecutorConfig
from runengine.invocation.errors import InvocationContractError, InvocationInfrastructureError
from runengine.invocation.models import InvocationOutcome

from lumora.admissions.models import AdmissionRecord
from lumora.admissions.ports import AdmissionStore
from lumora.admissions.validation import verify_stored_revision_digest
from lumora.budgets.errors import BudgetExhaustionMode
from lumora.budgets.models import (
    BudgetScope,
    BudgetScopeChain,
    LedgerEntryKey,
    LedgerEntryStatus,
    compute_default_budget_estimates,
)
from lumora.budgets.ports import BudgetLedger
from lumora.catalog import Catalog
from lumora.executions.adapters.run_engine.outbound.profiles import RunEngineProfileRegistry
from lumora.executions.gateway.adapters.dispatch_plan import resolve_pinned_step
from lumora.executions.gateway.errors import (
    GatewayAccessDeniedError,
    GatewayConflictError,
    GatewayPolicyDeniedError,
)
from lumora.executions.gateway.service import AttemptGateway
from lumora.operations.mediation import ExecutionPlacement
from lumora.programs.errors import ProgramAccessError, ProgramValidationError
from lumora.programs.occurrences import OccurrenceRegistry, StepOccurrenceStatus
from lumora.programs.revisions.environments import resolve_operation_environment_scope
from lumora.programs.revisions.manifest import RevisionManifest
from lumora.programs.store import ProgramStore
from lumora.sdk import ApprovalPolicy, DispatchPhase, NamedEnvironmentSpec, OwnedEnvironmentSpec


@dataclass(frozen=True)
class ResolvedClosureStep:
    """Verified owning revision/manifest and step details across root, inline, or pinned child."""

    record: AdmissionRecord
    owning_manifest: RevisionManifest
    qualified_slot: str
    local_slot: str
    operation_key: str
    config: dict[str, JsonValue]
    effective_environments: Mapping[str, NamedEnvironmentSpec]
    requires_approval: bool = False
    approval_policy: ApprovalPolicy = ApprovalPolicy.NONE


_SANDBOXED_RUNNER_TYPES = frozenset({"k8s", "openshell"})
_REMOTE_RUNNER_TYPES = frozenset({"k8s", "openshell", "celery"})


def classify_executor_target(target: ExecutorConfig | None) -> tuple[str | None, bool]:
    """Derive fail-closed (effective_placement, remote_target) from a concrete ExecutorConfig."""
    if target is None:
        return None, False
    eff_placement = "sandboxed" if target.runner_type in _SANDBOXED_RUNNER_TYPES else None
    return eff_placement, target.runner_type in _REMOTE_RUNNER_TYPES


def resolve_step_executor_target(
    profile_registry: RunEngineProfileRegistry | None, step: ResolvedClosureStep
) -> ExecutorConfig | None:
    """Resolve concrete worker-side ExecutorConfig for one verified step in closure."""
    if profile_registry is None:
        return None
    record = step.record
    pinned = next(
        (op for op in step.owning_manifest.operation_bindings if op.slot_path == step.local_slot),
        None,
    )
    requires_sandbox = record.placement is ExecutionPlacement.SANDBOXED
    try:
        if pinned is not None and pinned.environment is not None:
            spec = step.effective_environments.get(pinned.environment)
            if not isinstance(spec, OwnedEnvironmentSpec):
                raise GatewayPolicyDeniedError(
                    f"Step {step.qualified_slot!r} requires borrowed environment "
                    f"{pinned.environment!r}; launch via the parent Program"
                )
            return profile_registry.resolve_executor_config(
                record.principal_id, spec.profile, require_retained=True
            )
        profile = pinned.placement_profile if pinned is not None else None
        return profile_registry.resolve_placement_executor_config(
            record.principal_id, profile, requires_sandbox=requires_sandbox
        )
    except (PermissionError, ValueError) as exc:
        raise GatewayPolicyDeniedError(str(exc)) from None


def extract_engine_dispatch_phase(
    *,
    outcome: InvocationOutcome | None = None,
    exc_caught: BaseException | None = None,
) -> DispatchPhase | None:
    """Extract Run Engine's 3-state DispatchPhase from an InvocationOutcome or engine error."""
    raw_phase: EngineDispatchPhase | None = None
    if isinstance(exc_caught, (InvocationContractError, InvocationInfrastructureError)):
        if exc_caught.failure is not None:
            raw_phase = exc_caught.failure.dispatch_phase
    elif outcome is not None and outcome.failure is not None:
        raw_phase = outcome.failure.dispatch_phase
    if raw_phase is EngineDispatchPhase.PRE_DISPATCH:
        return DispatchPhase.PRE_DISPATCH
    if raw_phase is EngineDispatchPhase.DISPATCHED:
        return DispatchPhase.DISPATCHED
    if raw_phase is EngineDispatchPhase.UNKNOWN:
        return DispatchPhase.UNKNOWN
    return None


def classify_settlement_phase(
    *,
    succeeded: bool,
    cancelled: bool = False,
    token_id: str | None = None,
    dispatch_phase: DispatchPhase | None = None,
    exc_caught: BaseException | None = None,
) -> DispatchPhase:
    """Single fail-closed B-04 settlement classifier shared across all remote transports.

    Releases budget ONLY on affirmative ``PRE_DISPATCH`` evidence with zero minted token.
    All uncertain, timeout, cancellation, or unknown failures default to ``UNKNOWN`` so
    conservative ``HELD_OUTCOME_UNKNOWN`` holds are preserved (ADR-0003 B-04).
    """
    if succeeded:
        return DispatchPhase.DISPATCHED
    if cancelled or isinstance(exc_caught, (asyncio.CancelledError, TimeoutError)):
        return DispatchPhase.UNKNOWN
    if dispatch_phase is DispatchPhase.PRE_DISPATCH and token_id is None:
        return DispatchPhase.PRE_DISPATCH
    if dispatch_phase is DispatchPhase.DISPATCHED:
        return DispatchPhase.DISPATCHED
    return DispatchPhase.UNKNOWN


async def require_step_approval_if_needed(
    gateway: AttemptGateway,
    step: ResolvedClosureStep,
    *,
    execution_id: str,
    call_key: str,
    attempt: int,
) -> None:
    """Enforce attempt-scoped persisted approval for steps whose ApprovalPolicy requires it."""
    if not step.requires_approval:
        return
    approved = await gateway.approvals.has_approved_step(
        execution_id=execution_id,
        slot_path=step.qualified_slot,
        call_key=call_key,
        attempt=attempt,
        operation_key=step.operation_key,
    )
    if not approved:
        raise GatewayPolicyDeniedError(
            f"Step {step.qualified_slot!r} (attempt {attempt}) requires approval "
            f"({step.approval_policy.value}) via AttemptGateway; "
            "unapproved remote dispatch is denied"
        )


async def attach_narrowed_budget_scope(
    budgets: BudgetLedger,
    record: AdmissionRecord,
    *,
    scope_tag: str,
    budget_cap_microusd: int | None,
    parent_scope_ids: Sequence[str] | None = None,
) -> tuple[str, ...]:
    """Attach a deterministic narrowed child BudgetScope onto parent_scope_ids when capped."""
    assert record.budget is not None
    base_scopes = tuple(parent_scope_ids) if parent_scope_ids else record.budget.scope_ids
    if budget_cap_microusd is None:
        return base_scopes
    parent_scope_id = base_scopes[0]
    parent_snap = await budgets.get_scope(record.root_execution_id, parent_scope_id)
    mode = (
        parent_snap.scope.exhaustion_mode
        if parent_snap is not None
        else BudgetExhaustionMode.FAIL_FAST
    )
    eff_deadline = (
        parent_snap.scope.deadline_epoch_ms
        if parent_snap is not None and parent_snap.scope.deadline_epoch_ms is not None
        else record.budget.deadline_epoch_ms
    )
    raw_id = f"{record.root_execution_id}:{parent_scope_id}:{scope_tag}"
    scope_id = f"cap_{hashlib.sha256(raw_id.encode('utf-8')).hexdigest()[:16]}"
    scope = BudgetScope(
        scope_id=scope_id,
        root_execution_id=record.root_execution_id,
        parent_scope_id=parent_scope_id,
        max_cost_microusd=budget_cap_microusd,
        deadline_epoch_ms=eff_deadline,
        exhaustion_mode=mode,
    )
    parent_chain = BudgetScopeChain(
        root_execution_id=record.root_execution_id,
        scope_ids=base_scopes,
        deadline_epoch_ms=eff_deadline,
    )
    narrowed = await budgets.attach_child_scope(scope, parent_chain=parent_chain)
    return narrowed.scope_ids


async def resolve_budget_scope_ids(
    budgets: BudgetLedger,
    record: AdmissionRecord,
    *,
    execution_id: str,
    call_key: str,
    budget_cap_microusd: int | None,
    parent_scope_ids: Sequence[str] | None = None,
) -> tuple[str, ...]:
    """Return effective budget scope chain for one step attempt, narrowing when capped."""
    return await attach_narrowed_budget_scope(
        budgets,
        record,
        scope_tag=f"op:{execution_id}:{call_key}",
        budget_cap_microusd=budget_cap_microusd,
        parent_scope_ids=parent_scope_ids,
    )


async def reserve_step_budget_entry(
    budgets: BudgetLedger,
    record: AdmissionRecord,
    *,
    execution_id: str,
    call_key: str,
    attempt: int,
    reserved_microusd: int | None,
    budget_cap_microusd: int | None,
    parent_scope_ids: Sequence[str] | None,
    reuse_reserved: bool = False,
) -> tuple[LedgerEntryKey | None, bool, bool, tuple[str, ...]]:
    """Reserve a step budget entry; returns (ledger_key, owns_key, newly_reserved, scope_ids)."""
    if record.budget is None:
        return None, False, False, ()
    lkey = LedgerEntryKey(execution_id=execution_id, call_key=call_key, attempt=attempt)
    existing = await budgets.get_entry(record.root_execution_id, lkey)
    scope_ids = await resolve_budget_scope_ids(
        budgets,
        record,
        execution_id=execution_id,
        call_key=call_key,
        budget_cap_microusd=budget_cap_microusd,
        parent_scope_ids=parent_scope_ids,
    )
    if existing is not None:
        if reuse_reserved and existing.status is LedgerEntryStatus.RESERVED:
            return lkey, True, False, scope_ids
        raise GatewayConflictError(
            f"BudgetLedger entry already exists for {execution_id}:{call_key}#{attempt}"
        )
    snaps = await budgets.list_scopes(record.root_execution_id)
    est_cost, est_tokens = compute_default_budget_estimates(
        snaps, scope_ids, override_microusd=reserved_microusd
    )
    await budgets.reserve(
        record.root_execution_id,
        lkey,
        scope_ids,
        estimated_cost_microusd=est_cost,
        estimated_tokens=est_tokens,
    )
    return lkey, True, True, scope_ids


async def load_verified_step_in_closure(
    admissions: AdmissionStore, programs: ProgramStore, admission_id: str,
    *, slot_path: str | None, operation_key: str | None, catalog: Catalog | None = None,
    approval_granted: bool = False, enforce_approval: bool = True,
) -> ResolvedClosureStep:
    """Resolve root, inline, or pinned-child step while verifying every manifest digest."""
    record = await admissions.get_by_execution_id(admission_id)
    if record is None:
        raise GatewayAccessDeniedError(f"AdmissionRecord for {admission_id!r} not found")
    revision = await programs.get_revision(record.program_id, record.program_revision)
    if revision is None:
        raise GatewayAccessDeniedError(
            f"Pinned ProgramRevision {record.program_id}@{record.program_revision} not found"
        )
    manifest = RevisionManifest.model_validate(revision.manifest)
    verify_stored_revision_digest(revision, manifest)
    if manifest.content_digest != record.manifest_digest:
        raise GatewayAccessDeniedError("Stored ProgramRevision manifest digest mismatch")

    segments = [seg for seg in (slot_path or "").split("/") if seg]
    cur_rev, cur_manifest = revision, manifest
    cur_envs: dict[str, NamedEnvironmentSpec] = dict(manifest.environments)
    prefix_parts: list[str] = []

    while len(segments) > 1:
        parent_slot = segments.pop(0)
        child_pin = next(
            (p for p in cur_manifest.program_bindings if p.slot_path == parent_slot), None
        )
        if child_pin is None or child_pin.program_id is None or child_pin.revision is None:
            raise GatewayAccessDeniedError(
                f"Pinned child slot {parent_slot!r} not found in revision closure"
            )
        child_rev = await programs.get_revision(child_pin.program_id, child_pin.revision)
        if child_rev is None or child_rev.owner_id != record.program_owner_id:
            raise GatewayAccessDeniedError(
                f"Pinned child {child_pin.program_id}@{child_pin.revision} missing or unowned"
            )
        child_manifest = RevisionManifest.model_validate(child_rev.manifest)
        verify_stored_revision_digest(child_rev, child_manifest)
        if child_pin.content_digest and child_manifest.content_digest != child_pin.content_digest:
            raise GatewayAccessDeniedError(
                f"Pinned child {child_pin.program_id}@{child_pin.revision} digest mismatch"
            )
        try:
            parent_envs, _ = resolve_operation_environment_scope(
                cur_manifest, parent_slot, root_environments=cur_envs,
                root_env_placements={}, owner_id=record.principal_id, profile_catalog=None,
            )
        except (ProgramAccessError, ProgramValidationError) as exc:
            raise GatewayAccessDeniedError(str(exc)) from None
        next_envs: dict[str, NamedEnvironmentSpec] = dict(child_manifest.environments)
        for child_env, parent_env in child_pin.environment_imports.items():
            if parent_env in parent_envs:
                next_envs[child_env] = parent_envs[parent_env]
        cur_rev, cur_manifest, cur_envs = child_rev, child_manifest, next_envs
        prefix_parts.append(parent_slot)

    leaf_slot = segments[0] if segments else None
    local_slot, resolved_op, resolved_cfg, req_approval, resolved_policy = resolve_pinned_step(
        program_config=cur_rev.config, manifest=cur_manifest, slot_path=leaf_slot,
        operation_key=operation_key, catalog=catalog, coordinator_key=cur_rev.coordinator_key,
        approval_granted=approval_granted, enforce_approval=enforce_approval,
    )
    try:
        leaf_envs, _ = resolve_operation_environment_scope(
            cur_manifest, local_slot, root_environments=cur_envs,
            root_env_placements={}, owner_id=record.principal_id, profile_catalog=None,
        )
    except (ProgramAccessError, ProgramValidationError) as exc:
        raise GatewayAccessDeniedError(str(exc)) from None
    return ResolvedClosureStep(
        record=record, owning_manifest=cur_manifest,
        qualified_slot="/".join([*prefix_parts, local_slot]), local_slot=local_slot,
        operation_key=resolved_op, config=resolved_cfg, effective_environments=leaf_envs,
        requires_approval=req_approval, approval_policy=resolved_policy,
    )


async def record_occurrence_start(
    record: AdmissionRecord,
    *,
    occurrences: OccurrenceRegistry | None,
    occurrence_store: Any | None,
    occ_key: str,
    call_key: str,
    target_kind: Literal["operation", "program"],
    target_key: str,
    execution_id: str | None = None,
    attempt: int = 1,
    child_execution_id: str | None = None,
) -> None:
    """Persist occurrence start to both in-memory OccurrenceRegistry and MongoOccurrenceStore."""
    eff_exec = execution_id or record.execution_id
    now_ms = int(time.time() * 1000)
    if occurrences is not None:
        occurrences.get_or_create(eff_exec, record.principal_id).record_start(
            occurrence_key=occ_key,
            call_key=call_key,
            target_kind=target_kind,
            target_key=target_key,
            started_epoch_ms=now_ms,
            attempt=attempt,
            child_execution_id=child_execution_id,
        )
    if occurrence_store is not None:
        await occurrence_store.record_start(
            execution_id=eff_exec,
            owner_id=record.principal_id,
            occurrence_key=occ_key,
            call_key=call_key,
            target_kind=target_kind,
            target_key=target_key,
            started_epoch_ms=now_ms,
            attempt=attempt,
            child_execution_id=child_execution_id,
        )


async def record_occurrence_finish(
    record: AdmissionRecord,
    *,
    occurrences: OccurrenceRegistry | None,
    occurrence_store: Any | None,
    occ_key: str,
    call_key: str,
    status: StepOccurrenceStatus,
    execution_id: str | None = None,
    error_message: str | None = None,
    child_execution_id: str | None = None,
) -> None:
    """Persist occurrence finish to both in-memory OccurrenceRegistry and MongoOccurrenceStore."""
    eff_exec = execution_id or record.execution_id
    now_ms = int(time.time() * 1000)
    trimmed = error_message[:512] if error_message else None
    if occurrences is not None:
        occurrences.get_or_create(eff_exec, record.principal_id).record_finish(
            occurrence_key=occ_key,
            call_key=call_key,
            status=status,
            finished_epoch_ms=now_ms,
            error_message=trimmed,
            child_execution_id=child_execution_id,
        )
    if occurrence_store is not None:
        await occurrence_store.record_finish(
            execution_id=eff_exec,
            owner_id=record.principal_id,
            occurrence_key=occ_key,
            call_key=call_key,
            status=status,
            finished_epoch_ms=now_ms,
            error_message=trimmed,
            child_execution_id=child_execution_id,
        )
