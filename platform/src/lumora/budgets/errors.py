"""Typed error hierarchy for lumora.budgets (DP7b, ADR-0003 B-01..B-05)."""

from enum import StrEnum


class BudgetExhaustionMode(StrEnum):
    """Behavior when a budget scope is exhausted (ADR-0003 B-05)."""

    FAIL_FAST = "fail_fast"
    GRACEFUL = "graceful"


class BudgetDimension(StrEnum):
    """Resource dimension tracked by ExecutionBudget (ADR-0003 B-01)."""

    COST_MICROUSD = "cost_microusd"
    TOKENS = "tokens"
    WALL_TIME = "wall_time"


class BudgetError(Exception):
    """Base error for ExecutionBudget ledger and deadline enforcement."""


class BudgetExceededError(BudgetError):
    """Non-retryable error surfaced when any ancestor budget scope is exhausted (B-03, B-05)."""

    retryable: bool = False

    def __init__(
        self,
        *,
        scope_id: str,
        dimension: BudgetDimension,
        exhaustion_mode: BudgetExhaustionMode,
        requested: int,
        remaining: int,
        message: str | None = None,
    ) -> None:
        self.scope_id = scope_id
        self.dimension = dimension
        self.exhaustion_mode = exhaustion_mode
        self.requested = requested
        self.remaining = remaining
        super().__init__(
            message
            or (
                f"Budget scope {scope_id!r} exhausted on {dimension.value} "
                f"(requested={requested}, remaining={remaining}, mode={exhaustion_mode.value})"
            )
        )


class BudgetConflictError(BudgetError):
    """Raised when an idempotent ledger key or scope is reused with conflicting parameters."""


class BudgetScopeNotFoundError(BudgetError):
    """Raised when a referenced budget scope does not exist in the root execution tree."""


class BudgetValidationError(BudgetError):
    """Raised on invalid budget parameters (e.g. floats for micro-USD or widening child caps)."""


class DeadlineExceededError(BudgetError):
    """Non-retryable error raised when an execution's authoritative wall deadline expires (B-05)."""

    retryable: bool = False
