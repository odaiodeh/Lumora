"""Shared monotonic scope validation and 3-phase ledger invariants (ADR-0003 B-01..B-05)."""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass

from lumora.budgets.errors import (
    BudgetConflictError,
    BudgetDimension,
    BudgetExceededError,
    BudgetScopeNotFoundError,
    BudgetValidationError,
)
from lumora.budgets.models import (
    BudgetScope,
    BudgetScopeChain,
    BudgetScopeSnapshot,
    LedgerEntry,
    LedgerEntryStatus,
    SettlementReceipt,
    require_exact_nonneg_int,
    topup_storage_key,
)
from lumora.sdk import DispatchPhase


def validate_ancestor_linkage(
    scope_ids: tuple[str, ...],
    scopes_by_id: Mapping[str, BudgetScopeSnapshot],
) -> list[BudgetScopeSnapshot]:
    """Verify scope_ids forms a complete unbroken chain ending at the true root scope (B-02)."""
    if not scope_ids or len(set(scope_ids)) != len(scope_ids):
        raise BudgetValidationError("scope_chain must be a non-empty tuple of unique scope IDs")
    ancestors: list[BudgetScopeSnapshot] = []
    for sid in scope_ids:
        snap = scopes_by_id.get(sid)
        if snap is None:
            raise BudgetScopeNotFoundError(f"Budget scope {sid!r} does not exist")
        ancestors.append(snap)
    for idx in range(len(ancestors) - 1):
        expected_parent = ancestors[idx + 1].scope.scope_id
        if ancestors[idx].scope.parent_scope_id != expected_parent:
            raise BudgetValidationError(
                f"Broken ancestor chain: scope {ancestors[idx].scope.scope_id!r} parent is "
                f"{ancestors[idx].scope.parent_scope_id!r}, expected {expected_parent!r}"
            )
    if ancestors[-1].scope.parent_scope_id is not None:
        raise BudgetValidationError(
            f"Incomplete ancestor chain: terminal scope {ancestors[-1].scope.scope_id!r} "
            "is not the root scope"
        )
    return ancestors


def validate_child_monotonicity(
    child: BudgetScope,
    *,
    parent_chain: BudgetScopeChain,
    ancestors: Sequence[BudgetScopeSnapshot],
) -> BudgetScope:
    """Enforce B-02: a child scope may only narrow ancestor caps and deadlines, never widen."""
    if child.root_execution_id != parent_chain.root_execution_id:
        raise BudgetValidationError(
            f"Child scope root_execution_id {child.root_execution_id!r} != "
            f"parent root {parent_chain.root_execution_id!r}"
        )
    if child.scope_id in parent_chain.scope_ids:
        raise BudgetValidationError(
            f"Child scope_id {child.scope_id!r} already exists in parent chain"
        )
    if child.parent_scope_id is not None and child.parent_scope_id != parent_chain.scope_ids[0]:
        raise BudgetValidationError(
            f"Child parent_scope_id {child.parent_scope_id!r} must match immediate parent "
            f"{parent_chain.scope_ids[0]!r}"
        )
    for anc in ancestors:
        if (
            anc.scope.max_cost_microusd is not None
            and child.max_cost_microusd is not None
            and child.max_cost_microusd > anc.scope.max_cost_microusd
        ):
            raise BudgetValidationError(
                f"Child max_cost_microusd ({child.max_cost_microusd}) cannot widen ancestor "
                f"{anc.scope.scope_id!r} cap ({anc.scope.max_cost_microusd})"
            )
        if (
            anc.scope.max_tokens is not None
            and child.max_tokens is not None
            and child.max_tokens > anc.scope.max_tokens
        ):
            raise BudgetValidationError(
                f"Child max_tokens ({child.max_tokens}) cannot widen ancestor "
                f"{anc.scope.scope_id!r} cap ({anc.scope.max_tokens})"
            )
        if (
            anc.scope.deadline_epoch_ms is not None
            and child.deadline_epoch_ms is not None
            and child.deadline_epoch_ms > anc.scope.deadline_epoch_ms
        ):
            raise BudgetValidationError(
                f"Child deadline_epoch_ms ({child.deadline_epoch_ms}) cannot extend ancestor "
                f"{anc.scope.scope_id!r} deadline ({anc.scope.deadline_epoch_ms})"
            )
    effective_deadline = child.deadline_epoch_ms
    if parent_chain.deadline_epoch_ms is not None:
        if effective_deadline is None:
            effective_deadline = parent_chain.deadline_epoch_ms
        elif effective_deadline > parent_chain.deadline_epoch_ms:
            raise BudgetValidationError(
                f"Child deadline_epoch_ms ({effective_deadline}) cannot extend parent chain "
                f"deadline ({parent_chain.deadline_epoch_ms})"
            )
    return child.model_copy(
        update={
            "parent_scope_id": parent_chain.scope_ids[0],
            "deadline_epoch_ms": effective_deadline,
        }
    )


def find_scope_violation(
    scope_chain: tuple[str, ...],
    scopes_by_id: Mapping[str, BudgetScopeSnapshot],
    *,
    additional_cost_microusd: int,
    additional_tokens: int,
) -> BudgetExceededError | None:
    """Return the innermost ancestor scope violation for a reservation/top-up, or None."""
    cost = require_exact_nonneg_int(additional_cost_microusd, label="additional_cost_microusd")
    tokens = require_exact_nonneg_int(additional_tokens, label="additional_tokens")
    validate_ancestor_linkage(scope_chain, scopes_by_id)
    for sid in scope_chain:
        snap = scopes_by_id[sid]
        if snap.exhausted:
            return BudgetExceededError(
                scope_id=sid,
                dimension=BudgetDimension.COST_MICROUSD,
                exhaustion_mode=snap.scope.exhaustion_mode,
                requested=cost,
                remaining=snap.remaining_microusd or 0,
            )
        if snap.scope.max_cost_microusd is not None:
            remaining = snap.scope.max_cost_microusd - snap.committed_microusd
            if cost > remaining:
                return BudgetExceededError(
                    scope_id=sid,
                    dimension=BudgetDimension.COST_MICROUSD,
                    exhaustion_mode=snap.scope.exhaustion_mode,
                    requested=cost,
                    remaining=max(0, remaining),
                )
        if snap.scope.max_tokens is not None:
            rem_tok = snap.scope.max_tokens - snap.committed_tokens
            if tokens > rem_tok:
                return BudgetExceededError(
                    scope_id=sid,
                    dimension=BudgetDimension.TOKENS,
                    exhaustion_mode=snap.scope.exhaustion_mode,
                    requested=tokens,
                    remaining=max(0, rem_tok),
                )
    return None


def verify_idempotent_reserve(
    existing: LedgerEntry,
    *,
    scope_chain: tuple[str, ...],
    cost: int,
    tokens: int,
) -> LedgerEntry:
    """Compare reserve replay against immutable initial reservation parameters (B-03)."""
    if (
        existing.scope_chain == scope_chain
        and existing.initial_reserved_microusd == cost
        and existing.initial_reserved_tokens == tokens
    ):
        return existing
    raise BudgetConflictError(
        f"Ledger key {existing.key.execution_id}:{existing.key.call_key}#{existing.key.attempt} "
        "already exists with different initial reservation parameters"
    )


def verify_idempotent_topup(
    existing: LedgerEntry,
    *,
    topup_id: str,
    cost: int,
    tokens: int,
) -> LedgerEntry:
    """Validate that a repeated topup_id carries the exact same immutable delta (B-03)."""
    recorded = existing.topups[topup_storage_key(topup_id)]
    if recorded.cost_microusd == cost and recorded.tokens == tokens:
        return existing
    raise BudgetConflictError(
        f"Top-up ID {topup_id!r} already recorded with different delta "
        f"(recorded={recorded.cost_microusd}/{recorded.tokens}, requested={cost}/{tokens})"
    )


def classify_settlement(
    *,
    succeeded: bool,
    actual_cost_microusd: int | None,
    actual_tokens: int,
    dispatch_phase: DispatchPhase,
) -> tuple[LedgerEntryStatus, int | None, int | None]:
    """Determine target status & settled values under ADR-0003 B-03/B-04 rules."""
    tokens = require_exact_nonneg_int(actual_tokens, label="actual_tokens")
    if succeeded:
        if actual_cost_microusd is None:
            raise BudgetValidationError("Successful settlement requires exact actual_cost_microusd")
        cost = require_exact_nonneg_int(actual_cost_microusd, label="actual_cost_microusd")
        return LedgerEntryStatus.SETTLED, cost, tokens
    if dispatch_phase is DispatchPhase.PRE_DISPATCH:
        return LedgerEntryStatus.RELEASED_PRE_DISPATCH, 0, 0
    return LedgerEntryStatus.HELD_OUTCOME_UNKNOWN, None, None


def verify_idempotent_settlement(
    existing: LedgerEntry,
    *,
    target_status: LedgerEntryStatus,
    settled_cost: int | None,
    settled_tokens: int | None,
) -> LedgerEntry:
    """Return existing entry if settlement matches idempotently, else raise BudgetConflictError."""
    if (
        existing.status is target_status
        and existing.settled_microusd == settled_cost
        and existing.settled_tokens == settled_tokens
    ):
        return existing
    raise BudgetConflictError(
        f"Ledger entry {existing.key.execution_id}:{existing.key.call_key}#{existing.key.attempt} "
        f"already finalized as {existing.status.value} "
        f"(settled_microusd={existing.settled_microusd})"
    )


@dataclass(frozen=True)
class ReconcilePlan:
    """Per-dimension hold release & spend deltas for OUTCOME_UNKNOWN reconciliation (B-04)."""

    release_cost: int
    spend_cost: int
    release_tokens: int
    spend_tokens: int
    next_reserved_cost: int
    next_reserved_tokens: int
    next_settled_cost: int | None
    next_settled_tokens: int | None
    next_status: LedgerEntryStatus


def plan_hold_reconciliation(
    existing: LedgerEntry,
    receipt: SettlementReceipt,
) -> ReconcilePlan | None:
    """Compute per-dimension reconcile deltas; return None on exact idempotent replay."""
    for prev in existing.receipts:
        if prev.receipt_id == receipt.receipt_id:
            if prev == receipt:
                return None
            raise BudgetConflictError(
                f"Receipt ID {receipt.receipt_id!r} already applied with different values"
            )
    if existing.status is not LedgerEntryStatus.HELD_OUTCOME_UNKNOWN:
        raise BudgetConflictError(
            f"Ledger entry {existing.key.execution_id}:{existing.key.call_key}"
            f"#{existing.key.attempt} cannot be reconciled from status {existing.status.value}"
        )

    release_cost, spend_cost = 0, 0
    next_res_cost, next_set_cost = existing.reserved_microusd, existing.settled_microusd
    if receipt.actual_cost_microusd is not None:
        if existing.settled_microusd is not None:
            raise BudgetConflictError("Cost dimension is already settled for this hold")
        release_cost = existing.reserved_microusd
        spend_cost = receipt.actual_cost_microusd
        next_res_cost = 0
        next_set_cost = spend_cost

    release_tokens, spend_tokens = 0, 0
    next_res_tokens, next_set_tokens = existing.reserved_tokens, existing.settled_tokens
    if receipt.actual_tokens is not None:
        if existing.settled_tokens is not None:
            raise BudgetConflictError("Token dimension is already settled for this hold")
        release_tokens = existing.reserved_tokens
        spend_tokens = receipt.actual_tokens
        next_res_tokens = 0
        next_set_tokens = spend_tokens

    fully_settled = next_set_cost is not None and next_set_tokens is not None
    next_status = (
        LedgerEntryStatus.SETTLED_RECONCILED
        if fully_settled
        else LedgerEntryStatus.HELD_OUTCOME_UNKNOWN
    )
    return ReconcilePlan(
        release_cost=release_cost,
        spend_cost=spend_cost,
        release_tokens=release_tokens,
        spend_tokens=spend_tokens,
        next_reserved_cost=next_res_cost,
        next_reserved_tokens=next_res_tokens,
        next_settled_cost=next_set_cost,
        next_settled_tokens=next_set_tokens,
        next_status=next_status,
    )
