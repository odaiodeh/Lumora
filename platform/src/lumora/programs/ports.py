"""Narrow Program repository and downward ExecutionBudgetHook ports (DP5)."""

import asyncio
from collections.abc import Awaitable, Callable
from contextlib import AbstractAsyncContextManager
from typing import Protocol

from lumora.programs.domain.models import ProgramRef, ProgramRevision
from lumora.sdk import BudgetPort, DispatchPhase


class ProgramRepository(Protocol):
    async def get_revision(self, reference: ProgramRef) -> ProgramRevision: ...


class ExecutionBudgetHook(Protocol):
    """Downward port allowing DP7 BudgetLedger to govern DP5 ProgramRuntime without upward edges."""

    @property
    def deadline_epoch_ms(self) -> int | None: ...

    def check_deadline(self) -> float | None: ...

    def remaining_timeout(self, requested_timeout_seconds: float | None) -> float | None: ...

    def track_task(
        self, task: asyncio.Task[object] | None = None
    ) -> AbstractAsyncContextManager[None]: ...

    async def reserve(
        self,
        *,
        execution_id: str,
        call_key: str,
        attempt: int,
    ) -> None: ...

    def make_attempt_budget_port(
        self,
        *,
        execution_id: str,
        call_key: str,
        attempt: int,
    ) -> BudgetPort: ...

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
    ) -> None: ...

    async def reconcile_hold(
        self,
        *,
        execution_id: str,
        call_key: str,
        attempt: int,
        actual_cost_microusd: int | None,
        actual_tokens: int | None,
        receipt_id: str,
    ) -> None: ...

    def for_child(self, child_execution_id: str) -> ExecutionBudgetHook: ...

    async def with_call_cap(
        self,
        *,
        scope_key: str,
        max_cost_microusd: int,
    ) -> ExecutionBudgetHook: ...

    async def bounded_sleep(
        self, seconds: float, sleep_fn: Callable[[float], Awaitable[None]]
    ) -> None: ...
