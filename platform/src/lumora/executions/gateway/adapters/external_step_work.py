"""Work-limit, named-env placement, and reconcile-hold helpers for ExternalStepLifecycle (DP9)."""

import hashlib
from collections.abc import Awaitable, Callable, Mapping, Sequence
from typing import Any

from lumora.admissions.models import AdmissionRecord, identity_from_principal
from lumora.admissions.ports import AdmissionStore
from lumora.budgets.models import (
    LedgerEntryKey,
    LedgerEntryStatus,
    ReceiptSource,
    SettlementReceipt,
)
from lumora.budgets.ports import BudgetLedger
from lumora.catalog import Catalog
from lumora.executions.adapters.run_engine.outbound.profiles import RunEngineProfileRegistry
from lumora.executions.budgets import WorkBudgetRepository
from lumora.executions.domain.budgets import (
    WorkBudget,
    WorkKind,
    WorkReservation,
    WorkUsage,
)
from lumora.executions.gateway.adapters.run_engine_envelope import (
    AttemptDispatchRegistration,
    LumoraAttemptEnvelopeProvider,
)
from lumora.executions.gateway.adapters.step_closure import (
    ResolvedClosureStep,
    classify_executor_target,
    classify_settlement_phase,
    load_verified_step_in_closure,
    record_occurrence_finish,
    resolve_step_executor_target,
)
from lumora.executions.gateway.service import AttemptGateway
from lumora.programs.occurrences import OccurrenceRegistry, StepOccurrenceStatus
from lumora.programs.store import ProgramStore
from lumora.sdk import DispatchPhase, ReconcileOutcome, ReconcileResult


def resolve_named_env_flags(
    profile_registry: RunEngineProfileRegistry | None,
    step: ResolvedClosureStep,
) -> tuple[str | None, bool]:
    """Derive fail-closed (effective_placement, remote_target) from concrete executor target."""
    if profile_registry is None:
        return None, False
    return classify_executor_target(resolve_step_executor_target(profile_registry, step))


async def run_recover_step_after_activity_failure(
    *,
    admissions: AdmissionStore,
    budgets: BudgetLedger,
    gateway: AttemptGateway,
    occurrences: OccurrenceRegistry | None,
    occurrence_store: Any | None,
    admission_id: str | None = None,
    execution_id: str,
    call_key: str,
    attempt: int,
    slot_path: str | None,
    dispatch_phase: DispatchPhase,
    cancelled: bool = False,
    error_message: str | None = None,
) -> None:
    """Idempotently revoke active attempt token & settle RESERVED ledger after worker loss."""
    token_id = await gateway.find_active_token(
        execution_id=execution_id, call_key=call_key, attempt=attempt
    )
    if token_id is not None:
        await gateway.revoke_attempt(
            token_id, reason=error_message or "outer_activity_failed", mark_terminal=False
        )
    record = await admissions.get_by_execution_id(admission_id or execution_id)
    if record is None:
        return
    if record.budget is not None:
        lkey = LedgerEntryKey(execution_id=execution_id, call_key=call_key, attempt=attempt)
        entry = await budgets.get_entry(record.root_execution_id, lkey)
        if entry is not None and entry.status is LedgerEntryStatus.RESERVED:
            phase = classify_settlement_phase(
                succeeded=False, cancelled=cancelled,
                token_id=token_id, dispatch_phase=dispatch_phase,
            )
            await budgets.settle(
                record.root_execution_id, lkey, succeeded=False,
                actual_cost_microusd=None, actual_tokens=0, dispatch_phase=phase,
            )
    status = StepOccurrenceStatus.CANCELLED if cancelled else StepOccurrenceStatus.FAILED
    await record_occurrence_finish(
        record, occurrences=occurrences, occurrence_store=occurrence_store,
        occ_key=slot_path or call_key, call_key=call_key, status=status,
        execution_id=execution_id, error_message=error_message,
    )


async def _compute_admission_depth(
    admissions: AdmissionStore, record: AdmissionRecord, *, max_hops: int
) -> int:
    depth = 0
    parent_id = record.parent_execution_id
    while parent_id is not None and depth <= max_hops:
        depth += 1
        parent = await admissions.get_by_execution_id(parent_id)
        if parent is None:
            break
        parent_id = parent.parent_execution_id
    return depth


async def reserve_child_work_limit(
    *,
    admissions: AdmissionStore,
    work_budgets: WorkBudgetRepository | None,
    admission_id: str,
    parent_execution_id: str,
    child_workflow_id: str,
    call_key: str,
    relative_depth: int,
) -> None:
    """Enforce max_depth and idempotently reserve WorkKind.CHILD before durable child start."""
    record = await admissions.get_by_execution_id(admission_id)
    if record is None or record.work_limits is None:
        return
    base_depth = await _compute_admission_depth(
        admissions, record, max_hops=record.work_limits.max_depth + 2
    )
    total_depth = base_depth + max(1, relative_depth)
    budget = WorkBudget(
        root_execution_id=record.root_execution_id,
        owner=identity_from_principal(record.principal_id),
        limits=record.work_limits,
    )
    fingerprint = hashlib.sha256(f"{child_workflow_id}:{call_key}".encode()).hexdigest()
    reservation = WorkReservation(
        execution_id=parent_execution_id,
        key=f"child:{child_workflow_id}:{call_key}",
        kind=WorkKind.CHILD,
        depth=total_depth,
        fingerprint=fingerprint,
    )
    if work_budgets is None:
        WorkUsage(budget=budget).require_capacity(reservation)
        return
    await work_budgets.initialize(budget)
    await work_budgets.reserve(budget, reservation)


async def settle_reconcile_budget_hold(
    *,
    admissions: AdmissionStore,
    budgets: BudgetLedger,
    admission_id: str,
    execution_id: str,
    call_key: str,
    attempt: int,
    reconcile_result: ReconcileResult,
) -> None:
    """Settle a HELD_OUTCOME_UNKNOWN entry when reconcile returns authoritative usage."""
    if reconcile_result.outcome not in (ReconcileOutcome.SUCCEEDED, ReconcileOutcome.FAILED):
        return
    if (
        reconcile_result.actual_cost_microusd is None
        and reconcile_result.actual_tokens is None
    ):
        return
    record = await admissions.get_by_execution_id(admission_id)
    if record is None or record.budget is None:
        return
    receipt = SettlementReceipt(
        receipt_id=f"reconcile:{execution_id}:{call_key}:{attempt}",
        source=ReceiptSource.RECONCILE_HANDLER,
        actual_cost_microusd=reconcile_result.actual_cost_microusd,
        actual_tokens=reconcile_result.actual_tokens,
    )
    await budgets.reconcile_hold(
        record.root_execution_id,
        LedgerEntryKey(execution_id=execution_id, call_key=call_key, attempt=attempt),
        receipt,
    )


async def run_begin_named_env_reconcile(
    *,
    admissions: AdmissionStore,
    programs: ProgramStore,
    envelope_provider: LumoraAttemptEnvelopeProvider,
    profile_registry: RunEngineProfileRegistry | None,
    catalog: Catalog | None,
    require_env_id: Callable[..., Awaitable[str]],
    execution_id: str,
    call_key: str,
    attempt: int,
    slot_path: str | None,
    operation_key: str | None,
    namespace: str,
    workflow_id: str,
    admission_id: str | None = None,
    parent_budget_scope_ids: Sequence[str] | None = None,
    env_owner_workflow_id: str | None = None,
    env_owner_name: str | None = None,
    gateway_url: str | None = None,
) -> dict[str, Any]:
    """Register a separately scoped RE-09b reconcile lease bound to the retained env."""
    eff_admission_id = admission_id or execution_id
    step = await load_verified_step_in_closure(
        admissions, programs, eff_admission_id, slot_path=slot_path,
        operation_key=operation_key, catalog=catalog, enforce_approval=False,
    )
    eff_placement, is_remote = resolve_named_env_flags(profile_registry, step)
    env_id = await require_env_id(
        namespace=namespace, env_owner_workflow_id=env_owner_workflow_id,
        env_owner_name=env_owner_name,
    )
    rec_call_key = f"{call_key}:reconcile:{attempt}"
    lease_id = f"{rec_call_key}#a{attempt}"
    deadline_ms = (
        step.record.budget.deadline_epoch_ms if step.record.budget is not None else None
    )
    scope_ids = tuple(parent_budget_scope_ids or ())
    reg = AttemptDispatchRegistration(
        execution_id=execution_id, admission_id=eff_admission_id, call_key=rec_call_key,
        slot_path=step.qualified_slot, operation_key=step.operation_key,
        lumora_attempt=attempt, budget_scope_ids=scope_ids or None,
        deadline_epoch_ms=deadline_ms, gateway_url=gateway_url, mint_envelope=True,
        reconcile_of_call_key=call_key, effective_placement=eff_placement,
        remote_target=is_remote,
    )
    await envelope_provider.register_pending_step(
        namespace=namespace, workflow_id=workflow_id, lease_id=lease_id,
        registration=reg, env_id=env_id,
    )
    return {
        "execution_id": execution_id,
        "call_key": rec_call_key,
        "slot_path": step.qualified_slot,
        "operation_key": step.operation_key,
        "config": dict(step.config),
        "owner_id": step.record.program_owner_id,
        "attempt": attempt,
        "lease_id": lease_id,
        "budget_scope_ids": scope_ids,
    }


async def run_finish_named_env_reconcile(
    *,
    admissions: AdmissionStore,
    budgets: BudgetLedger,
    gateway: AttemptGateway,
    envelope_provider: LumoraAttemptEnvelopeProvider,
    admission_id: str | None = None,
    execution_id: str,
    call_key: str,
    attempt: int,
    lease_id: str,
    namespace: str,
    workflow_id: str,
    succeeded: bool,
    raw_value: Any = None,
    error_message: str | None = None,
) -> ReconcileResult:
    """Close reconcile token, settle original budget hold if authoritative, then pop lease."""
    token_id = await envelope_provider.last_token_id_for_step(
        namespace=namespace, workflow_id=workflow_id, lease_id=lease_id
    )
    await envelope_provider.close_step_token(
        namespace=namespace, workflow_id=workflow_id, lease_id=lease_id,
        succeeded=succeeded, mark_terminal=True, reason=error_message or "reconcile_finished",
    )
    if succeeded and isinstance(raw_value, Mapping):
        scrubbed = (
            await gateway.scrub_output_for_attempt(token_id, dict(raw_value))
            if token_id
            else dict(raw_value)
        )
        rec = ReconcileResult.model_validate(scrubbed)
        await settle_reconcile_budget_hold(
            admissions=admissions, budgets=budgets,
            admission_id=admission_id or execution_id, execution_id=execution_id,
            call_key=call_key, attempt=attempt, reconcile_result=rec,
        )
    else:
        scrubbed_err = (
            await gateway.scrub_error_for_attempt(token_id, error_message)
            if error_message and token_id
            else (error_message or "Reconcile receiver failed")
        )
        rec = ReconcileResult(outcome=ReconcileOutcome.STILL_UNKNOWN, message=scrubbed_err)
    await envelope_provider.complete_step(
        namespace=namespace, workflow_id=workflow_id, lease_id=lease_id,
        succeeded=succeeded, mark_terminal=True, reason=error_message or "reconcile_finished",
    )
    return rec
