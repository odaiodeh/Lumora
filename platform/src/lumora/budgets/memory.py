"""In-memory atomic BudgetLedger preserving exact ADR-0003 B-01..B-05 invariants."""

import asyncio
from dataclasses import dataclass, field

from lumora.budgets.errors import (
    BudgetConflictError,
    BudgetExhaustionMode,
    BudgetScopeNotFoundError,
    BudgetValidationError,
)
from lumora.budgets.models import (
    BudgetScope,
    BudgetScopeChain,
    BudgetScopeSnapshot,
    LedgerEntry,
    LedgerEntryKey,
    LedgerEntryStatus,
    SettlementReceipt,
    TopUpRecord,
    require_exact_nonneg_int,
    topup_storage_key,
)
from lumora.budgets.validation import (
    classify_settlement,
    find_scope_violation,
    plan_hold_reconciliation,
    validate_ancestor_linkage,
    validate_child_monotonicity,
    verify_idempotent_reserve,
    verify_idempotent_settlement,
    verify_idempotent_topup,
)
from lumora.sdk import DispatchPhase


@dataclass
class _RootTree:
    scopes: dict[str, BudgetScopeSnapshot] = field(default_factory=dict)
    entries: dict[str, LedgerEntry] = field(default_factory=dict)
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)


class InMemoryBudgetLedger:
    """In-memory atomic 3-phase BudgetLedger for pure unit tests (zero infra SDKs)."""

    def __init__(self) -> None:
        self._trees: dict[str, _RootTree] = {}

    def _tree_for(self, root_execution_id: str) -> _RootTree:
        tree = self._trees.get(root_execution_id)
        if tree is None:
            tree = _RootTree()
            self._trees[root_execution_id] = tree
        return tree

    async def create_root_scope(self, scope: BudgetScope) -> BudgetScopeSnapshot:
        if scope.parent_scope_id is not None:
            raise BudgetValidationError("Root BudgetScope cannot declare a parent_scope_id")
        tree = self._tree_for(scope.root_execution_id)
        async with tree.lock:
            existing = tree.scopes.get(scope.scope_id)
            if existing is not None:
                if existing.scope != scope:
                    raise BudgetConflictError(
                        f"Root budget scope {scope.scope_id!r} already exists with different limits"
                    )
                return existing.model_copy(deep=True)
            if any(s.scope.parent_scope_id is None for s in tree.scopes.values()):
                raise BudgetConflictError(
                    f"Root execution {scope.root_execution_id!r} already has a root budget scope"
                )
            snap = BudgetScopeSnapshot(scope=scope.model_copy(deep=True))
            tree.scopes[scope.scope_id] = snap
            return snap.model_copy(deep=True)

    async def attach_child_scope(
        self,
        scope: BudgetScope,
        *,
        parent_chain: BudgetScopeChain,
    ) -> BudgetScopeChain:
        tree = self._trees.get(parent_chain.root_execution_id)
        if tree is None:
            raise BudgetScopeNotFoundError(
                f"Root execution budget {parent_chain.root_execution_id!r} not found"
            )
        async with tree.lock:
            ancestors = validate_ancestor_linkage(parent_chain.scope_ids, tree.scopes)
            validated = validate_child_monotonicity(
                scope, parent_chain=parent_chain, ancestors=ancestors
            )
            existing = tree.scopes.get(validated.scope_id)
            if existing is not None:
                if existing.scope != validated:
                    raise BudgetConflictError(
                        f"Child budget scope {validated.scope_id!r} already exists with "
                        "different limits"
                    )
            else:
                tree.scopes[validated.scope_id] = BudgetScopeSnapshot(scope=validated)
            return BudgetScopeChain(
                root_execution_id=parent_chain.root_execution_id,
                scope_ids=(validated.scope_id, *parent_chain.scope_ids),
                deadline_epoch_ms=validated.deadline_epoch_ms,
                effective_exhaustion_mode=validated.exhaustion_mode,
            )

    async def reserve(
        self,
        root_execution_id: str,
        key: LedgerEntryKey,
        scope_chain: tuple[str, ...],
        *,
        estimated_cost_microusd: int,
        estimated_tokens: int = 0,
    ) -> LedgerEntry:
        cost = require_exact_nonneg_int(estimated_cost_microusd, label="estimated_cost_microusd")
        tokens = require_exact_nonneg_int(estimated_tokens, label="estimated_tokens")
        tree = self._trees.get(root_execution_id)
        if tree is None:
            raise BudgetScopeNotFoundError(
                f"Root execution budget {root_execution_id!r} not found"
            )
        ehash = key.entry_hash()
        async with tree.lock:
            existing = tree.entries.get(ehash)
            if existing is not None:
                return verify_idempotent_reserve(
                    existing, scope_chain=scope_chain, cost=cost, tokens=tokens
                ).model_copy(deep=True)
            violation = find_scope_violation(
                scope_chain, tree.scopes, additional_cost_microusd=cost, additional_tokens=tokens
            )
            if violation is not None:
                if violation.exhaustion_mode is BudgetExhaustionMode.FAIL_FAST:
                    self._mark_exhausted(tree, violation.scope_id)
                raise violation

            for sid in scope_chain:
                snap = tree.scopes[sid]
                tree.scopes[sid] = snap.model_copy(
                    update={
                        "reserved_microusd": snap.reserved_microusd + cost,
                        "reserved_tokens": snap.reserved_tokens + tokens,
                    }
                )
            entry = LedgerEntry(
                key=key,
                root_execution_id=root_execution_id,
                scope_chain=scope_chain,
                initial_reserved_microusd=cost,
                reserved_microusd=cost,
                initial_reserved_tokens=tokens,
                reserved_tokens=tokens,
                status=LedgerEntryStatus.RESERVED,
            )
            tree.entries[ehash] = entry
            return entry.model_copy(deep=True)

    async def top_up(
        self,
        root_execution_id: str,
        key: LedgerEntryKey,
        *,
        additional_cost_microusd: int,
        additional_tokens: int = 0,
        topup_id: str | None = None,
    ) -> LedgerEntry:
        cost = require_exact_nonneg_int(additional_cost_microusd, label="additional_cost_microusd")
        tokens = require_exact_nonneg_int(additional_tokens, label="additional_tokens")
        tree = self._trees.get(root_execution_id)
        if tree is None:
            raise BudgetScopeNotFoundError(
                f"Root execution budget {root_execution_id!r} not found"
            )
        ehash = key.entry_hash()
        async with tree.lock:
            entry = tree.entries.get(ehash)
            if entry is None:
                raise BudgetScopeNotFoundError(
                    f"Ledger entry {key.execution_id}:{key.call_key}#{key.attempt} not found"
                )
            tkey = topup_storage_key(topup_id) if topup_id is not None else None
            if topup_id is not None and tkey is not None and tkey in entry.topups:
                return verify_idempotent_topup(
                    entry, topup_id=topup_id, cost=cost, tokens=tokens
                ).model_copy(deep=True)
            if entry.status is not LedgerEntryStatus.RESERVED:
                raise BudgetConflictError(
                    f"Cannot top up finalized ledger entry (status={entry.status.value})"
                )
            violation = find_scope_violation(
                entry.scope_chain,
                tree.scopes,
                additional_cost_microusd=cost,
                additional_tokens=tokens,
            )
            if violation is not None:
                if violation.exhaustion_mode is BudgetExhaustionMode.FAIL_FAST:
                    self._mark_exhausted(tree, violation.scope_id)
                raise violation

            for sid in entry.scope_chain:
                snap = tree.scopes[sid]
                tree.scopes[sid] = snap.model_copy(
                    update={
                        "reserved_microusd": snap.reserved_microusd + cost,
                        "reserved_tokens": snap.reserved_tokens + tokens,
                    }
                )
            next_topups = dict(entry.topups)
            if topup_id is not None and tkey is not None:
                next_topups[tkey] = TopUpRecord(
                    topup_id=topup_id, cost_microusd=cost, tokens=tokens
                )
            updated = entry.model_copy(
                update={
                    "reserved_microusd": entry.reserved_microusd + cost,
                    "reserved_tokens": entry.reserved_tokens + tokens,
                    "version": entry.version + 1,
                    "topups": next_topups,
                }
            )
            tree.entries[ehash] = updated
            return updated.model_copy(deep=True)

    async def settle(
        self,
        root_execution_id: str,
        key: LedgerEntryKey,
        *,
        succeeded: bool,
        actual_cost_microusd: int | None = None,
        actual_tokens: int = 0,
        dispatch_phase: DispatchPhase = DispatchPhase.UNKNOWN,
    ) -> LedgerEntry:
        target_status, settled_cost, settled_tokens = classify_settlement(
            succeeded=succeeded,
            actual_cost_microusd=actual_cost_microusd,
            actual_tokens=actual_tokens,
            dispatch_phase=dispatch_phase,
        )
        tree = self._trees.get(root_execution_id)
        if tree is None:
            raise BudgetScopeNotFoundError(
                f"Root execution budget {root_execution_id!r} not found"
            )
        ehash = key.entry_hash()
        async with tree.lock:
            entry = tree.entries.get(ehash)
            if entry is None:
                raise BudgetScopeNotFoundError(
                    f"Ledger entry {key.execution_id}:{key.call_key}#{key.attempt} not found"
                )
            if entry.status is not LedgerEntryStatus.RESERVED:
                return verify_idempotent_settlement(
                    entry,
                    target_status=target_status,
                    settled_cost=settled_cost,
                    settled_tokens=settled_tokens,
                ).model_copy(deep=True)

            if target_status is LedgerEntryStatus.HELD_OUTCOME_UNKNOWN:
                held = entry.model_copy(
                    update={
                        "status": LedgerEntryStatus.HELD_OUTCOME_UNKNOWN,
                        "version": entry.version + 1,
                    }
                )
                tree.entries[ehash] = held
                return held.model_copy(deep=True)

            assert settled_cost is not None and settled_tokens is not None
            self._apply_scope_settlement(
                tree,
                entry.scope_chain,
                release_cost=entry.reserved_microusd,
                spend_cost=settled_cost,
                release_tokens=entry.reserved_tokens,
                spend_tokens=settled_tokens,
            )
            finalized = entry.model_copy(
                update={
                    "status": target_status,
                    "version": entry.version + 1,
                    "reserved_microusd": 0,
                    "reserved_tokens": 0,
                    "settled_microusd": settled_cost,
                    "settled_tokens": settled_tokens,
                }
            )
            tree.entries[ehash] = finalized
            return finalized.model_copy(deep=True)

    async def reconcile_hold(
        self,
        root_execution_id: str,
        key: LedgerEntryKey,
        receipt: SettlementReceipt,
    ) -> LedgerEntry:
        tree = self._trees.get(root_execution_id)
        if tree is None:
            raise BudgetScopeNotFoundError(
                f"Root execution budget {root_execution_id!r} not found"
            )
        ehash = key.entry_hash()
        async with tree.lock:
            entry = tree.entries.get(ehash)
            if entry is None:
                raise BudgetScopeNotFoundError(
                    f"Ledger entry {key.execution_id}:{key.call_key}#{key.attempt} not found"
                )
            plan = plan_hold_reconciliation(entry, receipt)
            if plan is None:
                return entry.model_copy(deep=True)
            self._apply_scope_settlement(
                tree,
                entry.scope_chain,
                release_cost=plan.release_cost,
                spend_cost=plan.spend_cost,
                release_tokens=plan.release_tokens,
                spend_tokens=plan.spend_tokens,
            )
            reconciled = entry.model_copy(
                update={
                    "status": plan.next_status,
                    "version": entry.version + 1,
                    "reserved_microusd": plan.next_reserved_cost,
                    "reserved_tokens": plan.next_reserved_tokens,
                    "settled_microusd": plan.next_settled_cost,
                    "settled_tokens": plan.next_settled_tokens,
                    "receipt": receipt,
                    "receipts": (*entry.receipts, receipt),
                }
            )
            tree.entries[ehash] = reconciled
            return reconciled.model_copy(deep=True)

    async def get_entry(self, root_execution_id: str, key: LedgerEntryKey) -> LedgerEntry | None:
        tree = self._trees.get(root_execution_id)
        if tree is None:
            return None
        async with tree.lock:
            entry = tree.entries.get(key.entry_hash())
            return entry.model_copy(deep=True) if entry is not None else None

    async def get_scope(
        self, root_execution_id: str, scope_id: str
    ) -> BudgetScopeSnapshot | None:
        tree = self._trees.get(root_execution_id)
        if tree is None:
            return None
        async with tree.lock:
            snap = tree.scopes.get(scope_id)
            return snap.model_copy(deep=True) if snap is not None else None

    async def list_scopes(self, root_execution_id: str) -> tuple[BudgetScopeSnapshot, ...]:
        tree = self._trees.get(root_execution_id)
        if tree is None:
            return ()
        async with tree.lock:
            return tuple(tree.scopes[k].model_copy(deep=True) for k in sorted(tree.scopes))

    @staticmethod
    def _apply_scope_settlement(
        tree: _RootTree,
        scope_chain: tuple[str, ...],
        *,
        release_cost: int,
        spend_cost: int,
        release_tokens: int,
        spend_tokens: int,
    ) -> None:
        for sid in scope_chain:
            snap = tree.scopes[sid]
            next_res_cost = max(0, snap.reserved_microusd - release_cost)
            next_spent_cost = snap.spent_microusd + spend_cost
            next_res_tok = max(0, snap.reserved_tokens - release_tokens)
            next_spent_tok = snap.spent_tokens + spend_tokens
            cost_overrun = (
                max(0, next_res_cost + next_spent_cost - snap.scope.max_cost_microusd)
                if snap.scope.max_cost_microusd is not None
                else 0
            )
            tok_overrun = (
                max(0, next_res_tok + next_spent_tok - snap.scope.max_tokens)
                if snap.scope.max_tokens is not None
                else 0
            )
            exhausted = snap.exhausted or (
                snap.scope.exhaustion_mode is BudgetExhaustionMode.FAIL_FAST
                and (cost_overrun > 0 or tok_overrun > 0)
            )
            tree.scopes[sid] = snap.model_copy(
                update={
                    "reserved_microusd": next_res_cost,
                    "spent_microusd": next_spent_cost,
                    "reserved_tokens": next_res_tok,
                    "spent_tokens": next_spent_tok,
                    "overrun_microusd": max(snap.overrun_microusd, cost_overrun),
                    "overrun_tokens": max(snap.overrun_tokens, tok_overrun),
                    "exhausted": exhausted,
                }
            )

    @staticmethod
    def _mark_exhausted(tree: _RootTree, scope_id: str) -> None:
        snap = tree.scopes.get(scope_id)
        if snap is not None:
            tree.scopes[scope_id] = snap.model_copy(update={"exhausted": True})
