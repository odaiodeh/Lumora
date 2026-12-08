"""Production Zero-Vault remote execution dispatcher wired to Run Engine RE-09 (M6, S-05)."""

import asyncio
from collections.abc import Callable, Mapping, Sequence
from typing import Any

from pydantic import JsonValue
from runengine.bootstrap.executors import InvocationExecutorBuilder
from runengine.core.refs import FunctionRef
from runengine.invocation.config import ExecutorConfig
from runengine.invocation.models import InvocationOutcome
from runengine.invocation.ports import InvocationExecutor
from runengine.invocation.service import InvocationService

from lumora.admissions.models import AdmissionRecord
from lumora.admissions.ports import AdmissionStore
from lumora.budgets.models import LedgerEntryKey, ReceiptSource, SettlementReceipt
from lumora.budgets.ports import BudgetLedger
from lumora.catalog import Catalog
from lumora.executions.adapters.run_engine.outbound.profiles import RunEngineProfileRegistry
from lumora.executions.budgets import WorkBudgetRepository
from lumora.executions.gateway.adapters.dispatch_plan import (
    RemoteDispatchResult,
    build_dispatch_inputs,
    sum_usage_reports,
)
from lumora.executions.gateway.adapters.external_step import ExternalStepLifecycle
from lumora.executions.gateway.adapters.run_engine_envelope import (
    AttemptDispatchKey,
    LumoraAttemptEnvelopeProvider,
)
from lumora.executions.gateway.adapters.step_closure import (
    classify_executor_target,
    classify_settlement_phase,
    extract_engine_dispatch_phase,
    load_verified_step_in_closure,
    record_occurrence_finish,
    record_occurrence_start,
    require_step_approval_if_needed,
    reserve_step_budget_entry,
    resolve_step_executor_target,
)
from lumora.executions.gateway.adapters.zero_vault_executor import ZeroVaultProcessExecutor
from lumora.executions.gateway.errors import (
    GatewayConflictError,
    GatewayPolicyDeniedError,
)
from lumora.executions.gateway.service import AttemptGateway
from lumora.programs.occurrences import OccurrenceRegistry, StepOccurrenceStatus
from lumora.programs.store import ProgramStore
from lumora.sdk import (
    BudgetReport,
    DispatchPhase,
    ReconcileOutcome,
    ReconcileResult,
)

DEFAULT_RECEIVER_MODULE = "lumora.bootstrap.receiver"
DEFAULT_RECEIVER_QUALNAME = "invoke_zero_vault_from_run_engine"
DEFAULT_RECONCILE_QUALNAME = "reconcile_zero_vault_from_run_engine"


class ZeroVaultExecutionDispatcher:
    """Production dispatcher executing admitted operations strictly through RE-09 envelopes."""

    def __init__(
        self,
        *,
        admission_store: AdmissionStore,
        program_store: ProgramStore,
        gateway: AttemptGateway,
        envelope_provider: LumoraAttemptEnvelopeProvider,
        budget_ledger: BudgetLedger,
        work_budgets: WorkBudgetRepository | None = None,
        catalog: Catalog | None = None,
        occurrence_registry: OccurrenceRegistry | None = None,
        occurrence_store: Any | None = None,
        profile_registry: RunEngineProfileRegistry | None = None,
        executor: InvocationExecutor | None = None,
        receiver_fn: Callable[..., Any] | None = None,
        default_namespace: str = "lumora-remote",
    ) -> None:
        self._admissions = admission_store
        self._programs = program_store
        self._gateway = gateway
        self._envelope_provider = envelope_provider
        self._budgets = budget_ledger
        self._catalog = catalog
        self._occurrences = occurrence_registry
        self._occurrence_store = occurrence_store
        self._profile_registry = profile_registry
        self._external_steps = ExternalStepLifecycle(
            admissions=admission_store,
            programs=program_store,
            gateway=gateway,
            envelope_provider=envelope_provider,
            budgets=budget_ledger,
            work_budgets=work_budgets,
            catalog=catalog,
            occurrences=occurrence_registry,
            occurrence_store=occurrence_store,
            profile_registry=profile_registry,
        )
        self._executor: InvocationExecutor = executor or ZeroVaultProcessExecutor(max_workers=2)
        self._service = InvocationService(
            self._executor,
            executor_factory=(
                self._build_executor_for_target if profile_registry is not None else None
            ),
            envelope_provider=self._envelope_provider,
        )
        self._receiver_target = (
            FunctionRef.from_callable(receiver_fn)
            if receiver_fn is not None
            else FunctionRef(module=DEFAULT_RECEIVER_MODULE, qualname=DEFAULT_RECEIVER_QUALNAME)
        )
        self._reconcile_target = FunctionRef(
            module=DEFAULT_RECEIVER_MODULE, qualname=DEFAULT_RECONCILE_QUALNAME
        )
        self._namespace = default_namespace

    def _build_executor_for_target(self, target_dict: dict[str, Any]) -> InvocationExecutor:
        """Keep local process/thread dispatch scrubbed; route remote runners via Run Engine."""
        if target_dict.get("runner_type") in {"process", "thread"}:
            return self._executor
        return InvocationExecutorBuilder.create_from_dict(target_dict)

    @property
    def external_steps(self) -> ExternalStepLifecycle:
        return self._external_steps

    def close(self) -> None:
        if callable(clean := getattr(self._executor, "clean", None)):
            clean()

    async def _scrub_dispatch_result(
        self,
        *,
        token_id: str | None,
        outcome: InvocationOutcome | None,
        exc_caught: BaseException | None,
    ) -> tuple[bool, JsonValue, str | None, Any]:
        succeeded = outcome is not None and outcome.success
        raw_val = outcome.value if succeeded and outcome is not None else None
        if succeeded:
            val = (
                raw_val["output"]
                if isinstance(raw_val, Mapping) and "output" in raw_val
                else raw_val
            )
            out = await self._gateway.scrub_output_for_attempt(token_id, val) if token_id else val
            return True, out, None, raw_val
        raw_msg = (
            outcome.failure.message or outcome.failure.kind
            if outcome is not None and outcome.failure is not None
            else (str(exc_caught) or type(exc_caught).__name__) if exc_caught is not None else None
        )
        if not raw_msg:
            return False, None, None, None
        err = (
            await self._gateway.scrub_error_for_attempt(token_id, raw_msg)
            if token_id
            else raw_msg
        )
        return False, None, err, None

    async def _finalize_dispatch(
        self,
        *,
        record: AdmissionRecord,
        dispatch_key: AttemptDispatchKey,
        ledger_key: LedgerEntryKey | None,
        owns_ledger_key: bool,
        outcome: InvocationOutcome | None,
        exc_caught: BaseException | None,
        mark_terminal: bool,
    ) -> tuple[bool, JsonValue, str | None, tuple[BudgetReport, ...], int, int, DispatchPhase]:
        token_id = await self._envelope_provider.last_token_id(dispatch_key)
        gw_usage = await self._gateway.recorded_usage(token_id) if token_id is not None else ()
        succeeded, scrubbed_out, scrubbed_err, raw_val = await self._scrub_dispatch_result(
            token_id=token_id, outcome=outcome, exc_caught=exc_caught
        )
        usage_reports, cost_uusd, tok_count = sum_usage_reports(gw_usage, raw_val)
        await self._envelope_provider.complete_dispatch(
            dispatch_key,
            succeeded=succeeded,
            mark_terminal=mark_terminal,
            reason=scrubbed_err or "dispatch_failed",
        )
        lost_fence = isinstance(exc_caught, GatewayConflictError) and token_id is None
        engine_phase = extract_engine_dispatch_phase(outcome=outcome, exc_caught=exc_caught)
        if engine_phase is None and isinstance(
            exc_caught, (GatewayPolicyDeniedError, GatewayConflictError)
        ):
            engine_phase = DispatchPhase.PRE_DISPATCH
        phase = classify_settlement_phase(
            succeeded=succeeded,
            cancelled=isinstance(exc_caught, asyncio.CancelledError),
            token_id=token_id,
            dispatch_phase=engine_phase,
            exc_caught=exc_caught,
        )
        if ledger_key is not None and owns_ledger_key and not lost_fence:
            await self._budgets.settle(
                record.root_execution_id,
                ledger_key,
                succeeded=succeeded,
                actual_cost_microusd=cost_uusd if succeeded else None,
                actual_tokens=tok_count if succeeded else 0,
                dispatch_phase=phase,
            )
        return succeeded, scrubbed_out, scrubbed_err, usage_reports, cost_uusd, tok_count, phase

    async def reconcile_budget_hold(
        self,
        *,
        admission_id: str | None = None,
        execution_id: str,
        call_key: str,
        attempt: int,
        actual_cost_microusd: int | None,
        actual_tokens: int | None,
    ) -> None:
        """Settle a HELD_OUTCOME_UNKNOWN ledger entry from an authoritative reconcile result."""
        record = await self._admissions.get_by_execution_id(admission_id or execution_id)
        if record is None or record.budget is None:
            return
        receipt = SettlementReceipt(
            receipt_id=f"reconcile:{execution_id}:{call_key}:{attempt}",
            source=ReceiptSource.RECONCILE_HANDLER,
            actual_cost_microusd=actual_cost_microusd,
            actual_tokens=actual_tokens,
        )
        await self._budgets.reconcile_hold(
            record.root_execution_id,
            LedgerEntryKey(execution_id=execution_id, call_key=call_key, attempt=attempt),
            receipt,
        )

    async def reconcile_admitted_operation(
        self,
        *,
        admission_id: str | None = None,
        execution_id: str,
        call_key: str,
        attempt: int,
        slot_path: str | None,
        operation_key: str | None,
        input_data: Mapping[str, JsonValue] | None = None,
        parent_budget_scope_ids: Sequence[str] | None = None,
        gateway_url: str | None = None,
    ) -> ReconcileResult:
        """Dispatch @op.reconcile strictly through verified placement & scoped Zero-Vault token."""
        step = await load_verified_step_in_closure(
            self._admissions,
            self._programs,
            admission_id or execution_id,
            slot_path=slot_path,
            operation_key=operation_key,
            catalog=self._catalog,
            enforce_approval=False,
        )
        step_target = resolve_step_executor_target(self._profile_registry, step)
        eff_placement, is_remote = classify_executor_target(step_target)
        rec_call_key = f"{call_key}:reconcile:{attempt}"
        dispatch_key, reg, origin, request = build_dispatch_inputs(
            namespace=self._namespace,
            receiver_target=self._reconcile_target,
            record=step.record,
            call_key=rec_call_key,
            attempt=attempt,
            resolved_slot=step.qualified_slot,
            resolved_op=step.operation_key,
            resolved_cfg=step.config,
            input_data=input_data,
            gateway_url=gateway_url,
            execution_id=execution_id,
            budget_scope_ids=tuple(parent_budget_scope_ids) if parent_budget_scope_ids else None,
            reconcile_of_call_key=call_key,
            effective_placement=eff_placement,
            remote_target=is_remote,
        )
        await self._envelope_provider.register_dispatch(dispatch_key, reg)
        outcome: InvocationOutcome | None = None
        try:
            outcome = await self._service.execute_with_origin(
                request, target=step_target, origin=origin
            )
        finally:
            await self._envelope_provider.complete_dispatch(
                dispatch_key,
                succeeded=bool(outcome is not None and outcome.success),
                mark_terminal=True,
                reason="reconcile_finished",
            )
        if outcome is None or not outcome.success or not isinstance(outcome.value, Mapping):
            msg = (
                outcome.failure.message
                if outcome is not None and outcome.failure is not None
                else "Reconcile receiver failed"
            )
            return ReconcileResult(outcome=ReconcileOutcome.STILL_UNKNOWN, message=msg)
        rec = ReconcileResult.model_validate(outcome.value)
        if rec.outcome in (ReconcileOutcome.SUCCEEDED, ReconcileOutcome.FAILED) and (
            rec.actual_cost_microusd is not None or rec.actual_tokens is not None
        ):
            await self.reconcile_budget_hold(
                admission_id=admission_id or execution_id,
                execution_id=execution_id,
                call_key=call_key,
                attempt=attempt,
                actual_cost_microusd=rec.actual_cost_microusd,
                actual_tokens=rec.actual_tokens,
            )
        return rec

    async def _dispatch_and_finalize(
        self, *, record: AdmissionRecord, execution_id: str, resolved_slot: str,
        resolved_op: str, call_key: str, attempt: int, step_target: ExecutorConfig | None,
        ledger_key: LedgerEntryKey | None, owns_ledger: bool,
        dispatch_key: AttemptDispatchKey, origin: Any, request: Any,
        timeout_seconds: float | None, mark_terminal: bool,
    ) -> RemoteDispatchResult:
        outcome: InvocationOutcome | None = None
        exc_caught: BaseException | None = None
        try:
            call = self._service.execute_with_origin(request, target=step_target, origin=origin)
            outcome = (
                await asyncio.wait_for(call, timeout=timeout_seconds)
                if timeout_seconds is not None
                else await call
            )
        except BaseException as exc:
            exc_caught = exc
        finally:
            fin = await self._run_cleanup_guarded(
                record=record, execution_id=execution_id, resolved_slot=resolved_slot,
                call_key=call_key, dispatch_key=dispatch_key, ledger_key=ledger_key,
                owns_ledger_key=owns_ledger, outcome=outcome, exc_caught=exc_caught,
                mark_terminal=mark_terminal,
            )
        succeeded, out, err, usage_reports, cost_uusd, tok_count, phase = fin
        if exc_caught is not None:
            raise exc_caught
        retryable = bool(
            outcome is not None
            and outcome.failure is not None
            and outcome.failure.retryable is not False
        )
        return RemoteDispatchResult(
            execution_id=execution_id, call_key=call_key, attempt=attempt,
            operation_key=resolved_op, succeeded=succeeded, output=out, error_message=err,
            dispatch_phase=phase, retryable=retryable, usage=usage_reports,
            settled_cost_microusd=cost_uusd, settled_tokens=tok_count,
        )

    async def execute_admitted_operation(
        self, *, execution_id: str, admission_id: str | None = None,
        call_key: str | None = None, attempt: int = 1, slot_path: str | None = None,
        operation_key: str | None = None, input_data: Mapping[str, JsonValue] | None = None,
        reserved_microusd: int | None = None, budget_cap_microusd: int | None = None,
        parent_budget_scope_ids: Sequence[str] | None = None,
        timeout_seconds: float | None = None, gateway_url: str | None = None,
        mark_terminal: bool = True,
    ) -> RemoteDispatchResult:
        """Reserve budget, register RE-09 origin, execute via Zero-Vault receiver, & settle."""
        step = await load_verified_step_in_closure(
            self._admissions, self._programs, admission_id or execution_id,
            slot_path=slot_path, operation_key=operation_key, catalog=self._catalog,
            enforce_approval=False,
        )
        record, resolved_slot, resolved_op = step.record, step.qualified_slot, step.operation_key
        effective_call_key = call_key or resolved_slot
        await require_step_approval_if_needed(
            self._gateway, step, execution_id=execution_id,
            call_key=effective_call_key, attempt=attempt,
        )
        step_target = resolve_step_executor_target(self._profile_registry, step)
        ledger_key, owns_ledger, _, scope_ids = await reserve_step_budget_entry(
            self._budgets, record, execution_id=execution_id, call_key=effective_call_key,
            attempt=attempt, reserved_microusd=reserved_microusd,
            budget_cap_microusd=budget_cap_microusd, parent_scope_ids=parent_budget_scope_ids,
        )
        eff_placement, is_remote = classify_executor_target(step_target)
        dispatch_key, reg, origin, request = build_dispatch_inputs(
            namespace=self._namespace, receiver_target=self._receiver_target, record=record,
            call_key=effective_call_key, attempt=attempt, resolved_slot=resolved_slot,
            resolved_op=resolved_op, resolved_cfg=step.config, input_data=input_data,
            gateway_url=gateway_url, execution_id=execution_id,
            budget_scope_ids=scope_ids or None,
            effective_placement=eff_placement,
            remote_target=is_remote,
        )
        await record_occurrence_start(
            record, occurrences=self._occurrences, occurrence_store=self._occurrence_store,
            occ_key=resolved_slot, call_key=effective_call_key, target_kind="operation",
            target_key=resolved_op, execution_id=execution_id, attempt=attempt,
        )
        await self._envelope_provider.register_dispatch(dispatch_key, reg)
        return await self._dispatch_and_finalize(
            record=record, execution_id=execution_id, resolved_slot=resolved_slot,
            resolved_op=resolved_op, call_key=effective_call_key, attempt=attempt,
            step_target=step_target, ledger_key=ledger_key, owns_ledger=owns_ledger,
            dispatch_key=dispatch_key, origin=origin, request=request,
            timeout_seconds=timeout_seconds, mark_terminal=mark_terminal,
        )

    async def _run_cleanup_guarded(
        self, *, record: AdmissionRecord, execution_id: str, resolved_slot: str, call_key: str,
        dispatch_key: AttemptDispatchKey, ledger_key: LedgerEntryKey | None,
        owns_ledger_key: bool, outcome: InvocationOutcome | None,
        exc_caught: BaseException | None, mark_terminal: bool,
    ) -> tuple[Any, ...]:
        async def _cleanup() -> tuple[Any, ...]:
            fin = await self._finalize_dispatch(
                record=record, dispatch_key=dispatch_key, ledger_key=ledger_key,
                owns_ledger_key=owns_ledger_key, outcome=outcome, exc_caught=exc_caught,
                mark_terminal=mark_terminal,
            )
            status = (
                StepOccurrenceStatus.COMPLETED
                if fin[0]
                else (
                    StepOccurrenceStatus.CANCELLED
                    if isinstance(exc_caught, asyncio.CancelledError)
                    else StepOccurrenceStatus.FAILED
                )
            )
            await record_occurrence_finish(
                record, occurrences=self._occurrences, occurrence_store=self._occurrence_store,
                occ_key=resolved_slot, call_key=call_key, status=status,
                execution_id=execution_id, error_message=fin[2],
            )
            return fin

        if isinstance(exc_caught, asyncio.CancelledError):
            return await asyncio.shield(_cleanup())
        return await _cleanup()
