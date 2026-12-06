"""Attempt-scoped budget top-up and replay-idempotent usage handler for AttemptGateway (B-03)."""

from collections.abc import Awaitable, Callable

from lumora.admissions.models import AdmissionRecord
from lumora.budgets.errors import BudgetExceededError, BudgetExhaustionMode
from lumora.budgets.models import LedgerEntryKey, LedgerEntryStatus
from lumora.budgets.ports import BudgetLedger
from lumora.executions.gateway.control import BudgetTopupFrame
from lumora.executions.gateway.errors import GatewayPolicyDeniedError
from lumora.executions.gateway.models import (
    BudgetTopupRequest,
    BudgetTopupResponse,
    BudgetUsageRequest,
    BudgetUsageResponse,
)
from lumora.executions.gateway.ports import AttemptStateStore, StoredAttemptSession
from lumora.operations.taint import TaintRedactor

type SiblingCancelCallback = Callable[[str, str, str], Awaitable[None]]


class GatewayBudgetHandler:
    """Executes incremental budget top-ups and idempotent usage reporting via BudgetLedger."""

    def __init__(
        self,
        *,
        state_store: AttemptStateStore,
        budget_ledger: BudgetLedger | None,
        on_fail_fast: SiblingCancelCallback,
        clock_ms: Callable[[], int],
    ) -> None:
        self._state = state_store
        self._budgets = budget_ledger
        self._on_fail_fast = on_fail_fast
        self._clock_ms = clock_ms

    async def current_remaining_microusd(
        self, session: StoredAttemptSession, record: AdmissionRecord
    ) -> int | None:
        if record.budget is None or self._budgets is None:
            return None
        key = LedgerEntryKey(
            execution_id=session.claims.execution_id,
            call_key=session.claims.call_key,
            attempt=session.claims.attempt,
        )
        entry = await self._budgets.get_entry(record.root_execution_id, key)
        if entry is None:
            return 0
        return max(0, entry.reserved_microusd - session.spent_microusd)

    async def request_topup(
        self,
        session: StoredAttemptSession,
        record: AdmissionRecord,
        request: BudgetTopupRequest,
    ) -> BudgetTopupResponse:
        resp, _ = await self._try_topup(session, record, request)
        return resp

    async def _try_topup(
        self,
        session: StoredAttemptSession,
        record: AdmissionRecord,
        request: BudgetTopupRequest,
    ) -> tuple[BudgetTopupResponse, BudgetExceededError | None]:
        token_id = session.claims.token_id
        seq = await self._state.next_topup_seq(token_id)
        topup_id = request.topup_id or (
            f"{session.claims.execution_id}:{session.claims.call_key}"
            f":{session.claims.attempt}:{seq}"
        )
        if record.budget is None or self._budgets is None:
            await self._state.publish_control(
                token_id,
                BudgetTopupFrame(
                    topup_id=topup_id,
                    approved=True,
                    granted_microusd=request.additional_microusd,
                    granted_tokens=request.additional_tokens,
                ),
                now_epoch_ms=self._clock_ms(),
            )
            return (
                BudgetTopupResponse(topup_id=topup_id, approved=True, remaining_microusd=None),
                None,
            )

        key = LedgerEntryKey(
            execution_id=session.claims.execution_id,
            call_key=session.claims.call_key,
            attempt=session.claims.attempt,
        )
        try:
            entry = await self._budgets.top_up(
                record.root_execution_id,
                key,
                additional_cost_microusd=request.additional_microusd,
                additional_tokens=request.additional_tokens,
                topup_id=topup_id,
            )
        except BudgetExceededError as exc:
            await self._state.publish_control(
                token_id,
                BudgetTopupFrame(topup_id=topup_id, approved=False, reason=str(exc)),
                now_epoch_ms=self._clock_ms(),
            )
            if exc.exhaustion_mode is BudgetExhaustionMode.FAIL_FAST:
                await self._on_fail_fast(record.root_execution_id, exc.scope_id, str(exc))
            return (
                BudgetTopupResponse(
                    topup_id=topup_id, approved=False, remaining_microusd=0, reason=str(exc)
                ),
                exc,
            )

        remaining = max(0, entry.reserved_microusd - session.spent_microusd)
        await self._state.publish_control(
            token_id,
            BudgetTopupFrame(
                topup_id=topup_id,
                approved=True,
                granted_microusd=request.additional_microusd,
                granted_tokens=request.additional_tokens,
                remaining_microusd=remaining,
            ),
            now_epoch_ms=self._clock_ms(),
        )
        return (
            BudgetTopupResponse(
                topup_id=topup_id, approved=True, remaining_microusd=remaining
            ),
            None,
        )

    async def record_usage(
        self,
        session: StoredAttemptSession,
        record: AdmissionRecord,
        redactor: TaintRedactor,
        request: BudgetUsageRequest,
    ) -> BudgetUsageResponse:
        token_id = session.claims.token_id
        clean_report = request.report.model_copy(
            update={
                "provider": (
                    redactor.redact_text(request.report.provider)
                    if request.report.provider is not None
                    else None
                ),
                "model": (
                    redactor.redact_text(request.report.model)
                    if request.report.model is not None
                    else None
                ),
            }
        )
        if record.budget is not None:
            if self._budgets is None:
                raise GatewayPolicyDeniedError(
                    "BudgetLedger is required to record usage on a budgeted attempt"
                )
            key = LedgerEntryKey(
                execution_id=session.claims.execution_id,
                call_key=session.claims.call_key,
                attempt=session.claims.attempt,
            )
            entry = await self._budgets.get_entry(record.root_execution_id, key)
            if entry is None or entry.status is not LedgerEntryStatus.RESERVED:
                raise GatewayPolicyDeniedError(
                    "Budgeted attempt has no active RESERVED BudgetLedger hold"
                )
        else:
            entry = None

        clean_usage_id = redactor.redact_text(request.usage_id)
        updated_sess, _ = await self._state.record_usage_idempotent(
            token_id, clean_usage_id, clean_report
        )
        if entry is None:
            return BudgetUsageResponse(recorded=True, remaining_microusd=None)
        cost_deficit = max(0, updated_sess.spent_microusd - entry.reserved_microusd)
        tok_deficit = max(0, updated_sess.spent_tokens - entry.reserved_tokens)
        if cost_deficit > 0 or tok_deficit > 0:
            topup, exceeded = await self._try_topup(
                updated_sess,
                record,
                BudgetTopupRequest(
                    additional_microusd=cost_deficit,
                    additional_tokens=tok_deficit,
                    topup_id=f"usage:{clean_usage_id}",
                ),
            )
            if not topup.approved:
                if exceeded is not None:
                    raise exceeded
                raise GatewayPolicyDeniedError(
                    topup.reason or "Budget top-up denied during remote usage reporting"
                )
            return BudgetUsageResponse(recorded=True, remaining_microusd=topup.remaining_microusd)
        return BudgetUsageResponse(
            recorded=True,
            remaining_microusd=max(0, entry.reserved_microusd - updated_sess.spent_microusd),
        )
