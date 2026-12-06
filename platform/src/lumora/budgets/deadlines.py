"""Authoritative workflow-time deadlines, timeout/token clamping, and monotonic tracking (B-05)."""

import time
from collections.abc import Callable

from lumora.budgets.errors import BudgetValidationError, DeadlineExceededError


def compute_deadline_epoch_ms(
    workflow_now_epoch_ms: int,
    *,
    parent_deadline_epoch_ms: int | None = None,
    max_wall_seconds: int | None = None,
) -> int | None:
    """Compute one monotonic absolute deadline from authoritative workflow.now() (B-02, B-05)."""
    if isinstance(workflow_now_epoch_ms, bool) or not isinstance(workflow_now_epoch_ms, int):
        raise BudgetValidationError("workflow_now_epoch_ms must be an exact integer")
    if workflow_now_epoch_ms < 0:
        raise BudgetValidationError("workflow_now_epoch_ms must be non-negative")

    candidate: int | None = None
    if max_wall_seconds is not None:
        if isinstance(max_wall_seconds, bool) or not isinstance(max_wall_seconds, int):
            raise BudgetValidationError("max_wall_seconds must be an exact integer")
        if max_wall_seconds <= 0:
            raise BudgetValidationError("max_wall_seconds must be positive")
        candidate = workflow_now_epoch_ms + (max_wall_seconds * 1000)

    if parent_deadline_epoch_ms is None:
        return candidate
    if isinstance(parent_deadline_epoch_ms, bool) or not isinstance(parent_deadline_epoch_ms, int):
        raise BudgetValidationError("parent_deadline_epoch_ms must be an exact integer")
    if candidate is None:
        return parent_deadline_epoch_ms
    return min(parent_deadline_epoch_ms, candidate)


def clamp_timeout_seconds(
    requested_timeout_seconds: float | None,
    *,
    deadline_epoch_ms: int | None,
    now_epoch_ms: int,
) -> float | None:
    """Clamp activity start_to_close_timeout to <= remaining wall deadline (B-05)."""
    if deadline_epoch_ms is None:
        return requested_timeout_seconds
    remaining_ms = deadline_epoch_ms - now_epoch_ms
    if remaining_ms <= 0:
        raise DeadlineExceededError(
            f"Authoritative execution deadline {deadline_epoch_ms} already expired"
        )
    remaining_seconds = remaining_ms / 1000.0
    if requested_timeout_seconds is None:
        return remaining_seconds
    return min(float(requested_timeout_seconds), remaining_seconds)


def clamp_token_exp_epoch_seconds(
    requested_exp_epoch_seconds: int,
    *,
    deadline_epoch_ms: int | None,
) -> int:
    """Clamp AttemptToken.exp (epoch seconds) to <= deadline (B-05, S-05)."""
    if isinstance(requested_exp_epoch_seconds, bool) or not isinstance(
        requested_exp_epoch_seconds, int
    ):
        raise BudgetValidationError("requested_exp_epoch_seconds must be an exact integer")
    if deadline_epoch_ms is None:
        return requested_exp_epoch_seconds
    deadline_seconds = deadline_epoch_ms // 1000
    if deadline_seconds <= 0:
        raise DeadlineExceededError("Authoritative execution deadline is non-positive")
    return min(requested_exp_epoch_seconds, deadline_seconds)


class MonotonicDeadlineTracker:
    """Host-local monotonic clock tracker enforcing remaining duration without clock-skew drift."""

    def __init__(
        self,
        *,
        remaining_ms: int,
        monotonic: Callable[[], float] | None = None,
        clock_ms: Callable[[], int] | None = None,
    ) -> None:
        if isinstance(remaining_ms, bool) or not isinstance(remaining_ms, int):
            raise BudgetValidationError("remaining_ms must be an exact integer")
        self._monotonic = monotonic or time.monotonic
        self._started = self._monotonic()
        self._clock_ms = clock_ms
        self._initial_clock_ms = clock_ms() if clock_ms is not None else None
        self._budget_seconds = max(0, remaining_ms) / 1000.0

    @classmethod
    def from_deadline(
        cls,
        *,
        deadline_epoch_ms: int,
        now_epoch_ms: int,
        monotonic: Callable[[], float] | None = None,
        clock_ms: Callable[[], int] | None = None,
    ) -> MonotonicDeadlineTracker:
        remaining_ms = deadline_epoch_ms - now_epoch_ms
        if remaining_ms <= 0:
            raise DeadlineExceededError(
                f"Authoritative execution deadline {deadline_epoch_ms} already expired"
            )
        return cls(remaining_ms=remaining_ms, monotonic=monotonic, clock_ms=clock_ms)

    def remaining_seconds(self) -> float:
        mono_elapsed = max(0.0, self._monotonic() - self._started)
        clock_elapsed = (
            max(0.0, (self._clock_ms() - self._initial_clock_ms) / 1000.0)
            if self._clock_ms is not None and self._initial_clock_ms is not None
            else 0.0
        )
        return max(0.0, self._budget_seconds - max(mono_elapsed, clock_elapsed))

    def is_expired(self) -> bool:
        return self.remaining_seconds() <= 0.0

    def check_remaining(self) -> float:
        remaining = self.remaining_seconds()
        if remaining <= 0.0:
            raise DeadlineExceededError("Local monotonic execution deadline expired")
        return remaining
