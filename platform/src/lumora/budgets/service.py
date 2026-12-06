"""Ledger-backed BudgetPort and ExecutionBudgetHook bridging DP7 budgets to DP5 runtime."""

import asyncio
import hashlib
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from contextlib import asynccontextmanager

from lumora.budgets.deadlines import MonotonicDeadlineTracker
from lumora.budgets.errors import (
    BudgetConflictError,
    BudgetExceededError,
    BudgetExhaustionMode,
    DeadlineExceededError,
)
from lumora.budgets.models import (
    BudgetScope,
    BudgetScopeChain,
    LedgerEntryKey,
    LedgerEntryStatus,
    ReceiptSource,
    SettlementReceipt,
    require_exact_nonneg_int,
)
from lumora.budgets.ports import BudgetLedger
from lumora.sdk import BudgetReport, DispatchPhase

type ScopeCancelCallback = Callable[[str], Awaitable[None]]


def _default_clock_ms() -> int:
    return int(time.time() * 1000)


class ScopeCancellationController:
    """Tracks FAIL_FAST exhausted scopes and triggers sibling task cancellation (B-05)."""

    def __init__(self) -> None:
        self._tasks_by_scope: dict[str, set[asyncio.Task[object]]] = {}
        self._exhausted_scopes: set[str] = set()

    def register_task(self, scope_chain: tuple[str, ...], task: asyncio.Task[object]) -> None:
        for sid in scope_chain:
            self._tasks_by_scope.setdefault(sid, set()).add(task)

    def unregister_task(self, scope_chain: tuple[str, ...], task: asyncio.Task[object]) -> None:
        for sid in scope_chain:
            bucket = self._tasks_by_scope.get(sid)
            if bucket is not None:
                bucket.discard(task)

    async def trigger_fail_fast(self, scope_id: str) -> None:
        """Immediately cancel every active sibling task running under exhausted scope_id."""
        self._exhausted_scopes.add(scope_id)
        current = asyncio.current_task()
        for task in list(self._tasks_by_scope.get(scope_id, ())):
            if task is not current and not task.done():
                task.cancel()

    def is_exhausted(self, scope_id: str) -> bool:
        return scope_id in self._exhausted_scopes


class LedgerBudgetPort:
    """Inward lumora.sdk.BudgetPort backed directly by Control-Plane BudgetLedger (B-03)."""

    def __init__(
        self,
        *,
        ledger: BudgetLedger,
        chain: BudgetScopeChain,
        entry_key: LedgerEntryKey,
        on_fail_fast: ScopeCancelCallback | None = None,
    ) -> None:
        self._ledger = ledger
        self._chain = chain
        self._key = entry_key
        self._on_fail_fast = on_fail_fast
        self._reports: list[BudgetReport] = []
        self._spent_microusd = 0
        self._spent_tokens = 0
        self._topup_seq = 0
        self._last_exceeded: BudgetExceededError | None = None

    @property
    def reports(self) -> tuple[BudgetReport, ...]:
        return tuple(self._reports)

    @property
    def spent_microusd(self) -> int:
        return self._spent_microusd

    @property
    def last_exceeded(self) -> BudgetExceededError | None:
        return self._last_exceeded

    async def remaining_microusd(self) -> int | None:
        entry = await self._ledger.get_entry(self._chain.root_execution_id, self._key)
        if entry is None:
            return None
        cost_rem = max(0, entry.reserved_microusd - self._spent_microusd)
        if cost_rem == 0:
            return 0
        if entry.reserved_tokens <= self._spent_tokens:
            scopes = await self._ledger.list_scopes(self._chain.root_execution_id)
            chain_set = set(self._chain.scope_ids)
            if any(
                s.scope.scope_id in chain_set and s.scope.max_tokens is not None for s in scopes
            ):
                return 0
        return cost_rem

    async def request_topup(
        self,
        additional_microusd: int,
        *,
        additional_tokens: int = 0,
    ) -> bool:
        delta = require_exact_nonneg_int(additional_microusd, label="additional_microusd")
        tok_delta = require_exact_nonneg_int(additional_tokens, label="additional_tokens")
        self._topup_seq += 1
        topup_id = (
            f"{self._key.execution_id}:{self._key.call_key}"
            f":{self._key.attempt}:{self._topup_seq}"
        )
        try:
            await self._ledger.top_up(
                self._chain.root_execution_id,
                self._key,
                additional_cost_microusd=delta,
                additional_tokens=tok_delta,
                topup_id=topup_id,
            )
            return True
        except BudgetExceededError as exc:
            self._last_exceeded = exc
            if (
                exc.exhaustion_mode is BudgetExhaustionMode.FAIL_FAST
                and self._on_fail_fast is not None
            ):
                await self._on_fail_fast(exc.scope_id)
            return False

    async def record_usage(self, report: BudgetReport) -> None:
        """Record actual usage and enforce funded holds across cost & token dimensions (B-03)."""
        self._reports.append(report)
        self._spent_microusd += int(report.cost_microusd)
        self._spent_tokens += int(report.input_tokens) + int(report.output_tokens)
        entry = await self._ledger.get_entry(self._chain.root_execution_id, self._key)
        if entry is None:
            return
        cost_deficit = max(0, self._spent_microusd - entry.reserved_microusd)
        tok_deficit = max(0, self._spent_tokens - entry.reserved_tokens)
        if cost_deficit > 0 or tok_deficit > 0:
            ok = await self.request_topup(cost_deficit, additional_tokens=tok_deficit)
            if not ok and self._last_exceeded is not None:
                raise self._last_exceeded


class LedgerBudgetHook:
    """Implements lumora.programs.ports.ExecutionBudgetHook over BudgetLedger (DP7 -> DP5)."""

    def __init__(
        self,
        *,
        ledger: BudgetLedger,
        chain: BudgetScopeChain,
        default_estimate_microusd: int = 0,
        default_estimate_tokens: int = 0,
        child_chains: Mapping[str, BudgetScopeChain] | None = None,
        cancellation: ScopeCancellationController | None = None,
        on_fail_fast: ScopeCancelCallback | None = None,
        clock_ms: Callable[[], int] | None = None,
        monotonic: Callable[[], float] | None = None,
    ) -> None:
        self._ledger = ledger
        self._chain = chain
        self._est_cost = require_exact_nonneg_int(
            default_estimate_microusd, label="default_estimate_microusd"
        )
        self._est_tokens = require_exact_nonneg_int(
            default_estimate_tokens, label="default_estimate_tokens"
        )
        self._child_chains = dict(child_chains or {})
        self._cancellation = cancellation or ScopeCancellationController()
        self._extra_on_fail_fast = on_fail_fast
        self._clock_ms = clock_ms or _default_clock_ms
        self._monotonic = monotonic or time.monotonic
        self._tracker: MonotonicDeadlineTracker | None = None
        if chain.deadline_epoch_ms is not None:
            rem_ms = chain.deadline_epoch_ms - self._clock_ms()
            self._tracker = MonotonicDeadlineTracker(
                remaining_ms=max(0, rem_ms),
                monotonic=self._monotonic,
                clock_ms=clock_ms,
            )

    @property
    def chain(self) -> BudgetScopeChain:
        return self._chain

    @property
    def cancellation(self) -> ScopeCancellationController:
        return self._cancellation

    @property
    def deadline_epoch_ms(self) -> int | None:
        return self._chain.deadline_epoch_ms

    def check_deadline(self) -> float | None:
        """Verify monotonic deadline has not expired and return remaining seconds (B-05)."""
        if self._tracker is None:
            return None
        return self._tracker.check_remaining()

    def remaining_timeout(self, requested_timeout_seconds: float | None) -> float | None:
        """Clamp requested timeout against host-local monotonic deadline tracker (B-05)."""
        if self._tracker is None:
            return requested_timeout_seconds
        remaining = self._tracker.check_remaining()
        if requested_timeout_seconds is None:
            return remaining
        return min(float(requested_timeout_seconds), remaining)

    @asynccontextmanager
    async def track_task(self, task: asyncio.Task[object] | None = None) -> AsyncIterator[None]:
        """Bind an active task to this scope chain for automatic FAIL_FAST cancellation (B-05)."""
        target = task or asyncio.current_task()
        if target is None:
            yield
            return
        self._cancellation.register_task(self._chain.scope_ids, target)
        try:
            yield
        finally:
            self._cancellation.unregister_task(self._chain.scope_ids, target)

    async def _trigger_fail_fast(self, scope_id: str) -> None:
        await self._cancellation.trigger_fail_fast(scope_id)
        if self._extra_on_fail_fast is not None:
            await self._extra_on_fail_fast(scope_id)

    async def reserve(
        self,
        *,
        execution_id: str,
        call_key: str,
        attempt: int,
    ) -> None:
        self.check_deadline()
        key = LedgerEntryKey(execution_id=execution_id, call_key=call_key, attempt=attempt)
        try:
            entry = await self._ledger.reserve(
                self._chain.root_execution_id,
                key,
                self._chain.scope_ids,
                estimated_cost_microusd=self._est_cost,
                estimated_tokens=self._est_tokens,
            )
        except BudgetExceededError as exc:
            if exc.exhaustion_mode is BudgetExhaustionMode.FAIL_FAST:
                await self._trigger_fail_fast(exc.scope_id)
            raise
        if entry.status is not LedgerEntryStatus.RESERVED:
            raise BudgetConflictError(
                f"Attempt {execution_id}:{call_key}#{attempt} is already "
                f"{entry.status.value}; refusing duplicate dispatch"
            )

    def make_attempt_budget_port(
        self,
        *,
        execution_id: str,
        call_key: str,
        attempt: int,
    ) -> LedgerBudgetPort:
        return LedgerBudgetPort(
            ledger=self._ledger,
            chain=self._chain,
            entry_key=LedgerEntryKey(
                execution_id=execution_id, call_key=call_key, attempt=attempt
            ),
            on_fail_fast=self._trigger_fail_fast,
        )

    async def settle(
        self,
        *,
        execution_id: str,
        call_key: str,
        attempt: int,
        succeeded: bool,
        actual_cost_microusd: int | None,
        actual_tokens: int,
        dispatch_phase: DispatchPhase,
    ) -> None:
        key = LedgerEntryKey(execution_id=execution_id, call_key=call_key, attempt=attempt)
        await self._ledger.settle(
            self._chain.root_execution_id,
            key,
            succeeded=succeeded,
            actual_cost_microusd=actual_cost_microusd,
            actual_tokens=actual_tokens,
            dispatch_phase=dispatch_phase,
        )
        for scope_id in self._chain.scope_ids:
            snap = await self._ledger.get_scope(self._chain.root_execution_id, scope_id)
            if (
                snap is not None
                and snap.exhausted
                and snap.scope.exhaustion_mode is BudgetExhaustionMode.FAIL_FAST
            ):
                await self._trigger_fail_fast(scope_id)

    async def reconcile_hold(
        self,
        *,
        execution_id: str,
        call_key: str,
        attempt: int,
        actual_cost_microusd: int | None,
        actual_tokens: int | None,
        receipt_id: str,
    ) -> None:
        key = LedgerEntryKey(execution_id=execution_id, call_key=call_key, attempt=attempt)
        receipt = SettlementReceipt(
            receipt_id=receipt_id,
            source=ReceiptSource.RECONCILE_HANDLER,
            actual_cost_microusd=actual_cost_microusd,
            actual_tokens=actual_tokens,
        )
        await self._ledger.reconcile_hold(self._chain.root_execution_id, key, receipt)

    def for_child(self, child_execution_id: str) -> LedgerBudgetHook:
        child_chain = self._child_chains.get(child_execution_id, self._chain)
        return self._derive_hook(child_chain)

    async def with_call_cap(
        self,
        *,
        scope_key: str,
        max_cost_microusd: int,
    ) -> LedgerBudgetHook:
        """Attach a monotonically narrowed child cost scope for one call or child subtree."""
        cap = require_exact_nonneg_int(max_cost_microusd, label="budget_cap_microusd")
        parent_scope_id = self._chain.scope_ids[-1]
        parent_snap = await self._ledger.get_scope(self._chain.root_execution_id, parent_scope_id)
        mode = (
            parent_snap.scope.exhaustion_mode
            if parent_snap is not None
            else BudgetExhaustionMode.FAIL_FAST
        )
        raw_id = f"{self._chain.root_execution_id}:{parent_scope_id}:{scope_key}"
        scope_id = f"cap_{hashlib.sha256(raw_id.encode('utf-8')).hexdigest()[:16]}"
        scope = BudgetScope(
            scope_id=scope_id,
            root_execution_id=self._chain.root_execution_id,
            parent_scope_id=parent_scope_id,
            max_cost_microusd=cap,
            deadline_epoch_ms=self._chain.deadline_epoch_ms,
            exhaustion_mode=mode,
        )
        narrowed_chain = await self._ledger.attach_child_scope(scope, parent_chain=self._chain)
        return self._derive_hook(narrowed_chain)

    def _derive_hook(self, chain: BudgetScopeChain) -> LedgerBudgetHook:
        return LedgerBudgetHook(
            ledger=self._ledger,
            chain=chain,
            default_estimate_microusd=self._est_cost,
            default_estimate_tokens=self._est_tokens,
            child_chains=self._child_chains,
            cancellation=self._cancellation,
            on_fail_fast=self._extra_on_fail_fast,
            clock_ms=self._clock_ms,
            monotonic=self._monotonic,
        )

    async def bounded_sleep(
        self, seconds: float, sleep_fn: Callable[[float], Awaitable[None]]
    ) -> None:
        """Sleep up to seconds, failing closed with DeadlineExceededError on expiry."""
        if seconds <= 0:
            self.check_deadline()
            return
        if self._tracker is None:
            await sleep_fn(seconds)
            return
        remaining = self._tracker.check_remaining()
        if seconds > remaining:
            await sleep_fn(remaining)
            raise DeadlineExceededError("Execution wall deadline expired during wait")
        await sleep_fn(seconds)
