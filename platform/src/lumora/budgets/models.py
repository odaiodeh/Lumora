"""Exact integer micro-USD budget scope, ledger entry, and receipt models (ADR-0003 B-01..B-05)."""

import hashlib
import json
from collections.abc import Sequence
from enum import StrEnum
from typing import Annotated

from pydantic import Field, StrictInt, model_validator

from lumora.budgets.errors import BudgetExhaustionMode
from lumora.sdk import SdkModel

type NonNegStrictInt = Annotated[StrictInt, Field(ge=0)]
type PositiveStrictInt = Annotated[StrictInt, Field(ge=1)]

SCOPE_ID_PATTERN = r"^[A-Za-z0-9_-]{1,128}$"


def require_exact_nonneg_int(value: object, *, label: str) -> int:
    """Enforce exact non-negative integer accounting (rejecting floats and bools; B-01)."""
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"{label} must be an exact non-negative integer (B-01)")
    return value


class LedgerEntryStatus(StrEnum):
    """Lifecycle states of a 3-phase BudgetLedger entry (B-03, B-04)."""

    RESERVED = "reserved"
    SETTLED = "settled"
    RELEASED_PRE_DISPATCH = "released_pre_dispatch"
    HELD_OUTCOME_UNKNOWN = "held_outcome_unknown"
    SETTLED_RECONCILED = "settled_reconciled"


class ReceiptSource(StrEnum):
    """Authoritative sources permitted to settle an OUTCOME_UNKNOWN conservative hold (B-04)."""

    RECONCILE_HANDLER = "reconcile_handler"
    PROVIDER_USAGE = "provider_usage"
    AUDITED_OPERATOR = "audited_operator"


class ExecutionBudgetSpec(SdkModel):
    """Declarative monetary, token, and wall-time cap requested for a scope (B-01, B-05)."""

    max_cost_microusd: NonNegStrictInt | None = None
    max_tokens: NonNegStrictInt | None = None
    max_wall_seconds: PositiveStrictInt | None = None
    exhaustion_mode: BudgetExhaustionMode = BudgetExhaustionMode.FAIL_FAST

    @model_validator(mode="after")
    def _validate_non_empty(self) -> ExecutionBudgetSpec:
        if (
            self.max_cost_microusd is None
            and self.max_tokens is None
            and self.max_wall_seconds is None
        ):
            raise ValueError(
                "ExecutionBudgetSpec must declare at least one of "
                "max_cost_microusd, max_tokens, or max_wall_seconds"
            )
        return self


class BudgetScope(SdkModel):
    """Immutable definition of one scope node inside a root execution's scope hierarchy (B-02)."""

    scope_id: str = Field(pattern=SCOPE_ID_PATTERN)
    root_execution_id: str = Field(min_length=1)
    parent_scope_id: str | None = Field(default=None, pattern=SCOPE_ID_PATTERN)
    max_cost_microusd: NonNegStrictInt | None = None
    max_tokens: NonNegStrictInt | None = None
    deadline_epoch_ms: NonNegStrictInt | None = None
    exhaustion_mode: BudgetExhaustionMode = BudgetExhaustionMode.FAIL_FAST


class BudgetScopeSnapshot(SdkModel):
    """Live exact integer utilization snapshot for a single BudgetScope."""

    scope: BudgetScope
    reserved_microusd: NonNegStrictInt = 0
    spent_microusd: NonNegStrictInt = 0
    reserved_tokens: NonNegStrictInt = 0
    spent_tokens: NonNegStrictInt = 0
    overrun_microusd: NonNegStrictInt = 0
    overrun_tokens: NonNegStrictInt = 0
    exhausted: bool = False

    @property
    def committed_microusd(self) -> int:
        return self.reserved_microusd + self.spent_microusd

    @property
    def remaining_microusd(self) -> int | None:
        if self.scope.max_cost_microusd is None:
            return None
        return max(0, self.scope.max_cost_microusd - self.committed_microusd)

    @property
    def committed_tokens(self) -> int:
        return self.reserved_tokens + self.spent_tokens

    @property
    def remaining_tokens(self) -> int | None:
        if self.scope.max_tokens is None:
            return None
        return max(0, self.scope.max_tokens - self.committed_tokens)


class BudgetScopeChain(SdkModel):
    """Ordered monotonic ancestor chain [self_scope?, ..., parent_scope, root_scope] (B-02)."""

    root_execution_id: str = Field(min_length=1)
    scope_ids: tuple[str, ...] = Field(min_length=1)
    deadline_epoch_ms: NonNegStrictInt | None = None
    effective_exhaustion_mode: BudgetExhaustionMode = BudgetExhaustionMode.FAIL_FAST

    @model_validator(mode="after")
    def _validate_unique_scopes(self) -> BudgetScopeChain:
        if len(set(self.scope_ids)) != len(self.scope_ids):
            raise ValueError("BudgetScopeChain.scope_ids must be unique")
        return self


class LedgerEntryKey(SdkModel):
    """Unique replay-idempotent ledger key (execution_id, call_key, attempt) (B-03)."""

    execution_id: str = Field(min_length=1)
    call_key: str = Field(min_length=1)
    attempt: PositiveStrictInt = 1

    def entry_hash(self) -> str:
        raw = json.dumps(
            [self.execution_id, self.call_key, self.attempt],
            separators=(",", ":"),
            ensure_ascii=False,
        )
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def topup_storage_key(topup_id: str) -> str:
    """Collision-resistant dot/dollar-safe storage key for idempotent top-up maps (B-03)."""
    return hashlib.sha256(topup_id.encode("utf-8")).hexdigest()[:32]


class TopUpRecord(SdkModel):
    """Immutable recorded delta for an idempotent top-up request (B-03)."""

    topup_id: str = ""
    cost_microusd: NonNegStrictInt
    tokens: NonNegStrictInt = 0


class SettlementReceipt(SdkModel):
    """Auditable receipt settling cost and/or token dimensions of an OUTCOME_UNKNOWN hold (B-04)."""

    receipt_id: str = Field(min_length=1)
    source: ReceiptSource
    actual_cost_microusd: NonNegStrictInt | None = None
    actual_tokens: NonNegStrictInt | None = None
    actor_id: str | None = None
    audit_reason: str = ""

    @model_validator(mode="after")
    def _validate_receipt(self) -> SettlementReceipt:
        if self.actual_cost_microusd is None and self.actual_tokens is None:
            raise ValueError(
                "SettlementReceipt must supply actual_cost_microusd and/or actual_tokens"
            )
        if self.source is ReceiptSource.AUDITED_OPERATOR:
            if not (self.actor_id and self.actor_id.strip()):
                raise ValueError("AUDITED_OPERATOR receipt requires a non-empty actor_id")
            if not self.audit_reason.strip():
                raise ValueError("AUDITED_OPERATOR receipt requires a non-empty audit_reason")
        return self


class LedgerEntry(SdkModel):
    """Persisted 3-phase reservation/settlement record for one attempt (B-03, B-04)."""

    key: LedgerEntryKey
    root_execution_id: str = Field(min_length=1)
    scope_chain: tuple[str, ...] = Field(min_length=1)
    initial_reserved_microusd: NonNegStrictInt
    reserved_microusd: NonNegStrictInt
    settled_microusd: NonNegStrictInt | None = None
    initial_reserved_tokens: NonNegStrictInt = 0
    reserved_tokens: NonNegStrictInt = 0
    settled_tokens: NonNegStrictInt | None = None
    status: LedgerEntryStatus
    version: NonNegStrictInt = 0
    topups: dict[str, TopUpRecord] = Field(default_factory=dict)
    receipt: SettlementReceipt | None = None
    receipts: tuple[SettlementReceipt, ...] = ()


def compute_default_budget_estimates(
    snapshots: Sequence[BudgetScopeSnapshot],
    scope_ids: Sequence[str],
    *,
    override_microusd: int | None = None,
    override_tokens: int | None = None,
    default_cost: int = 1000,
    default_tokens: int = 1,
) -> tuple[int, int]:
    """Compute conservative default cost and token estimates across active budget scopes."""
    if override_microusd is not None and override_tokens is not None:
        return (max(0, override_microusd), max(0, override_tokens))
    chain_ids = set(scope_ids)
    active = [s for s in snapshots if s.scope.scope_id in chain_ids]
    cost_caps = [s.scope.max_cost_microusd for s in active if s.scope.max_cost_microusd is not None]
    token_caps = [s.scope.max_tokens for s in active if s.scope.max_tokens is not None]
    est_cost = (
        max(0, override_microusd)
        if override_microusd is not None
        else (max(1, min(default_cost, min(cost_caps))) if cost_caps else 0)
    )
    est_tokens = (
        max(0, override_tokens)
        if override_tokens is not None
        else (max(1, min(default_tokens, min(token_caps))) if token_caps else 0)
    )
    return (est_cost, est_tokens)
