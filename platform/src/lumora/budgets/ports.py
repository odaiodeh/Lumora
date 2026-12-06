"""Narrow BudgetLedger hexagonal port (DP7b, ADR-0003 B-01..B-05)."""

from typing import Protocol

from lumora.budgets.models import (
    BudgetScope,
    BudgetScopeChain,
    BudgetScopeSnapshot,
    LedgerEntry,
    LedgerEntryKey,
    SettlementReceipt,
)
from lumora.sdk import DispatchPhase


class BudgetLedger(Protocol):
    """Atomic 3-phase multi-scope micro-USD & token BudgetLedger port."""

    async def create_root_scope(self, scope: BudgetScope) -> BudgetScopeSnapshot: ...

    async def attach_child_scope(
        self,
        scope: BudgetScope,
        *,
        parent_chain: BudgetScopeChain,
    ) -> BudgetScopeChain: ...

    async def reserve(
        self,
        root_execution_id: str,
        key: LedgerEntryKey,
        scope_chain: tuple[str, ...],
        *,
        estimated_cost_microusd: int,
        estimated_tokens: int = 0,
    ) -> LedgerEntry: ...

    async def top_up(
        self,
        root_execution_id: str,
        key: LedgerEntryKey,
        *,
        additional_cost_microusd: int,
        additional_tokens: int = 0,
        topup_id: str | None = None,
    ) -> LedgerEntry: ...

    async def settle(
        self,
        root_execution_id: str,
        key: LedgerEntryKey,
        *,
        succeeded: bool,
        actual_cost_microusd: int | None = None,
        actual_tokens: int = 0,
        dispatch_phase: DispatchPhase = DispatchPhase.UNKNOWN,
    ) -> LedgerEntry: ...

    async def reconcile_hold(
        self,
        root_execution_id: str,
        key: LedgerEntryKey,
        receipt: SettlementReceipt,
    ) -> LedgerEntry: ...

    async def get_entry(
        self,
        root_execution_id: str,
        key: LedgerEntryKey,
    ) -> LedgerEntry | None: ...

    async def get_scope(
        self,
        root_execution_id: str,
        scope_id: str,
    ) -> BudgetScopeSnapshot | None: ...

    async def list_scopes(self, root_execution_id: str) -> tuple[BudgetScopeSnapshot, ...]: ...
