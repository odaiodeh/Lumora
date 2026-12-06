"""Monotonic budget-chain planning and materialization helpers for AdmitExecution (DP7c)."""

from lumora.admissions.errors import AdmissionValidationError
from lumora.admissions.models import (
    AdmissionRecord,
    AdmitExecutionRequest,
    derive_scope_id,
    identity_from_principal,
)
from lumora.budgets.deadlines import compute_deadline_epoch_ms
from lumora.budgets.errors import BudgetScopeNotFoundError
from lumora.budgets.models import BudgetScope, BudgetScopeChain
from lumora.budgets.ports import BudgetLedger
from lumora.budgets.validation import validate_ancestor_linkage, validate_child_monotonicity
from lumora.executions.budgets import WorkBudgetRepository
from lumora.executions.domain.budgets import WorkBudget, WorkLimits


def resolve_work_limits(
    request_limits: WorkLimits | None,
    parent: AdmissionRecord | None,
) -> WorkLimits | None:
    """Inherit root-wide WorkLimits across child admissions and reject conflicting overrides."""
    if parent is None or parent.work_limits is None:
        return request_limits
    if request_limits is None:
        return parent.work_limits
    if request_limits != parent.work_limits:
        raise AdmissionValidationError(
            "Child admission cannot override root-wide WorkLimits established on parent execution"
        )
    return parent.work_limits


async def plan_budget_chain(
    request: AdmitExecutionRequest,
    *,
    budgets: BudgetLedger | None,
    execution_id: str,
    root_execution_id: str,
    has_parent: bool,
    parent_chain: BudgetScopeChain | None,
    workflow_now_ms: int,
) -> BudgetScopeChain | None:
    """Validate and derive the deterministic BudgetScopeChain for an AdmissionRecord."""
    spec = request.budget_spec
    if parent_chain is None and spec is None:
        return None
    if spec is None:
        return parent_chain
    if budgets is None:
        raise AdmissionValidationError("BudgetLedger is required when budget_spec is provided")

    deadline_ms = compute_deadline_epoch_ms(
        workflow_now_ms,
        parent_deadline_epoch_ms=(
            parent_chain.deadline_epoch_ms if parent_chain is not None else None
        ),
        max_wall_seconds=spec.max_wall_seconds,
    )
    if parent_chain is not None:
        scope_id = derive_scope_id(execution_id, is_root=False)
        scopes_by_id = {
            snap.scope.scope_id: snap for snap in await budgets.list_scopes(root_execution_id)
        }
        if not scopes_by_id:
            raise BudgetScopeNotFoundError(
                f"Root execution budget {root_execution_id!r} not found"
            )
        ancestors = validate_ancestor_linkage(parent_chain.scope_ids, scopes_by_id)
        candidate = BudgetScope(
            scope_id=scope_id,
            root_execution_id=root_execution_id,
            parent_scope_id=parent_chain.scope_ids[0],
            max_cost_microusd=spec.max_cost_microusd,
            max_tokens=spec.max_tokens,
            deadline_epoch_ms=deadline_ms,
            exhaustion_mode=spec.exhaustion_mode,
        )
        validated = validate_child_monotonicity(
            candidate, parent_chain=parent_chain, ancestors=ancestors
        )
        return BudgetScopeChain(
            root_execution_id=root_execution_id,
            scope_ids=(validated.scope_id, *parent_chain.scope_ids),
            deadline_epoch_ms=validated.deadline_epoch_ms,
            effective_exhaustion_mode=validated.exhaustion_mode,
        )

    if has_parent:
        # Represent an unbudgeted root once with a deterministic unbounded root scope.
        root_scope_id = derive_scope_id(root_execution_id, is_root=True)
        child_scope_id = derive_scope_id(execution_id, is_root=False)
        return BudgetScopeChain(
            root_execution_id=root_execution_id,
            scope_ids=(child_scope_id, root_scope_id),
            deadline_epoch_ms=deadline_ms,
            effective_exhaustion_mode=spec.exhaustion_mode,
        )

    root_scope_id = derive_scope_id(execution_id, is_root=True)
    return BudgetScopeChain(
        root_execution_id=root_execution_id,
        scope_ids=(root_scope_id,),
        deadline_epoch_ms=deadline_ms,
        effective_exhaustion_mode=spec.exhaustion_mode,
    )


async def materialize_budgets(
    record: AdmissionRecord,
    request: AdmitExecutionRequest,
    *,
    budgets: BudgetLedger | None,
    work_budgets: WorkBudgetRepository | None,
    parent_chain: BudgetScopeChain | None,
) -> None:
    """Idempotently create planned ExecutionBudget scopes and WorkBudget root documents."""
    if record.budget is not None and request.budget_spec is not None:
        if budgets is None:
            raise AdmissionValidationError(
                "BudgetLedger is required when budget_spec is provided"
            )
        spec = request.budget_spec
        scope_id = record.budget.scope_ids[0]
        if parent_chain is not None:
            child_scope = BudgetScope(
                scope_id=scope_id,
                root_execution_id=record.root_execution_id,
                parent_scope_id=parent_chain.scope_ids[0],
                max_cost_microusd=spec.max_cost_microusd,
                max_tokens=spec.max_tokens,
                deadline_epoch_ms=record.budget.deadline_epoch_ms,
                exhaustion_mode=record.budget.effective_exhaustion_mode,
            )
            await budgets.attach_child_scope(child_scope, parent_chain=parent_chain)
        elif len(record.budget.scope_ids) == 2:
            root_scope_id = record.budget.scope_ids[1]
            await budgets.create_root_scope(
                BudgetScope(
                    scope_id=root_scope_id,
                    root_execution_id=record.root_execution_id,
                )
            )
            unbounded_parent = BudgetScopeChain(
                root_execution_id=record.root_execution_id,
                scope_ids=(root_scope_id,),
            )
            child_scope = BudgetScope(
                scope_id=scope_id,
                root_execution_id=record.root_execution_id,
                parent_scope_id=root_scope_id,
                max_cost_microusd=spec.max_cost_microusd,
                max_tokens=spec.max_tokens,
                deadline_epoch_ms=record.budget.deadline_epoch_ms,
                exhaustion_mode=record.budget.effective_exhaustion_mode,
            )
            await budgets.attach_child_scope(child_scope, parent_chain=unbounded_parent)
        else:
            root_scope = BudgetScope(
                scope_id=scope_id,
                root_execution_id=record.root_execution_id,
                max_cost_microusd=spec.max_cost_microusd,
                max_tokens=spec.max_tokens,
                deadline_epoch_ms=record.budget.deadline_epoch_ms,
                exhaustion_mode=record.budget.effective_exhaustion_mode,
            )
            await budgets.create_root_scope(root_scope)

    if record.work_limits is not None and work_budgets is not None:
        await work_budgets.initialize(
            WorkBudget(
                root_execution_id=record.root_execution_id,
                owner=identity_from_principal(record.principal_id),
                limits=record.work_limits,
            )
        )
