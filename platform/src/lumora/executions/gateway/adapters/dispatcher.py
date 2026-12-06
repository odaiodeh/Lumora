"""Production Zero-Vault remote execution dispatcher wired to Run Engine RE-09 (M6, S-05)."""

import asyncio
import time
from collections.abc import Callable, Mapping
from typing import Any

from pydantic import JsonValue
from runengine.core.enums import DispatchPhase as EngineDispatchPhase
from runengine.core.refs import FunctionRef
from runengine.invocation.errors import InvocationContractError, InvocationInfrastructureError
from runengine.invocation.models import InvocationOutcome
from runengine.invocation.ports import InvocationExecutor
from runengine.invocation.service import InvocationService

from lumora.admissions.models import AdmissionRecord
from lumora.admissions.ports import AdmissionStore
from lumora.admissions.validation import verify_stored_revision_digest
from lumora.budgets.models import LedgerEntryKey
from lumora.budgets.ports import BudgetLedger
from lumora.executions.gateway.adapters.dispatch_plan import (
    RemoteDispatchResult,
    build_dispatch_inputs,
    resolve_pinned_step,
    sum_usage_reports,
)
from lumora.executions.gateway.adapters.run_engine_envelope import (
    AttemptDispatchKey,
    LumoraAttemptEnvelopeProvider,
)
from lumora.executions.gateway.adapters.zero_vault_executor import ZeroVaultProcessExecutor
from lumora.executions.gateway.errors import GatewayAccessDeniedError, GatewayConflictError
from lumora.executions.gateway.service import AttemptGateway
from lumora.programs.occurrences import OccurrenceRegistry, StepOccurrenceStatus
from lumora.programs.revisions.manifest import RevisionManifest
from lumora.programs.store import ProgramStore
from lumora.sdk import BudgetReport, DispatchPhase

DEFAULT_RECEIVER_MODULE = "lumora.bootstrap.receiver"
DEFAULT_RECEIVER_QUALNAME = "invoke_zero_vault_from_run_engine"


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
        occurrence_registry: OccurrenceRegistry | None = None,
        executor: InvocationExecutor | None = None,
        receiver_fn: Callable[..., Any] | None = None,
        default_namespace: str = "lumora-remote",
    ) -> None:
        self._admissions = admission_store
        self._programs = program_store
        self._gateway = gateway
        self._envelope_provider = envelope_provider
        self._budgets = budget_ledger
        self._occurrences = occurrence_registry
        self._executor: InvocationExecutor = executor or ZeroVaultProcessExecutor(max_workers=2)
        self._service = InvocationService(self._executor, envelope_provider=self._envelope_provider)
        self._receiver_target = (
            FunctionRef.from_callable(receiver_fn)
            if receiver_fn is not None
            else FunctionRef(module=DEFAULT_RECEIVER_MODULE, qualname=DEFAULT_RECEIVER_QUALNAME)
        )
        self._namespace = default_namespace

    def close(self) -> None:
        if callable(clean := getattr(self._executor, "clean", None)):
            clean()

    async def _reserve_budget_if_needed(
        self,
        record: AdmissionRecord,
        *,
        call_key: str,
        attempt: int,
        reserved_microusd: int | None,
    ) -> tuple[LedgerEntryKey | None, bool]:
        if record.budget is None:
            return None, False
        key = LedgerEntryKey(
            execution_id=record.execution_id, call_key=call_key, attempt=attempt
        )
        existing = await self._budgets.get_entry(record.root_execution_id, key)
        if existing is not None:
            raise GatewayConflictError(
                f"BudgetLedger entry already exists for {record.execution_id}:{call_key}#{attempt}"
            )
        amount = reserved_microusd if reserved_microusd is not None else 1
        await self._budgets.reserve(
            record.root_execution_id,
            key,
            record.budget.scope_ids,
            estimated_cost_microusd=max(0, amount),
        )
        return key, True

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
    ) -> tuple[bool, JsonValue, str | None, tuple[BudgetReport, ...], int, int]:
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
        if ledger_key is not None and owns_ledger_key and not lost_fence:
            phase = self._classify_settlement_phase(
                succeeded=succeeded, token_id=token_id, outcome=outcome, exc_caught=exc_caught
            )
            await self._budgets.settle(
                record.root_execution_id,
                ledger_key,
                succeeded=succeeded,
                actual_cost_microusd=cost_uusd if succeeded else None,
                actual_tokens=tok_count if succeeded else 0,
                dispatch_phase=phase,
            )
        return succeeded, scrubbed_out, scrubbed_err, usage_reports, cost_uusd, tok_count

    @staticmethod
    def _classify_settlement_phase(
        *,
        succeeded: bool,
        token_id: str | None,
        outcome: InvocationOutcome | None,
        exc_caught: BaseException | None,
    ) -> DispatchPhase:
        if succeeded:
            return DispatchPhase.DISPATCHED
        if (
            isinstance(exc_caught, (InvocationContractError, InvocationInfrastructureError))
            and exc_caught.failure is not None
            and exc_caught.failure.dispatch_phase is EngineDispatchPhase.PRE_DISPATCH
        ):
            return DispatchPhase.PRE_DISPATCH
        if token_id is None:
            return DispatchPhase.PRE_DISPATCH
        if isinstance(exc_caught, asyncio.CancelledError) or outcome is None:
            return DispatchPhase.UNKNOWN
        return DispatchPhase.DISPATCHED

    async def _load_verified_step(
        self,
        execution_id: str,
        *,
        slot_path: str | None,
        operation_key: str | None,
    ) -> tuple[AdmissionRecord, str, str, dict[str, JsonValue]]:
        record = await self._admissions.get_by_execution_id(execution_id)
        if record is None:
            raise GatewayAccessDeniedError(f"AdmissionRecord for {execution_id!r} not found")
        revision = await self._programs.get_revision(record.program_id, record.program_revision)
        if revision is None:
            raise GatewayAccessDeniedError(
                f"Pinned ProgramRevision {record.program_id}@{record.program_revision} not found"
            )
        manifest = RevisionManifest.model_validate(revision.manifest)
        verify_stored_revision_digest(revision, manifest)
        if manifest.content_digest != record.manifest_digest:
            raise GatewayAccessDeniedError("Stored ProgramRevision manifest digest mismatch")
        resolved_slot, resolved_op, resolved_cfg = resolve_pinned_step(
            program_config=revision.config,
            manifest=manifest,
            slot_path=slot_path,
            operation_key=operation_key,
        )
        return record, resolved_slot, resolved_op, resolved_cfg

    def _record_occurrence_start(
        self,
        record: AdmissionRecord,
        *,
        slot: str,
        call_key: str,
        op_key: str,
        attempt: int,
    ) -> None:
        if self._occurrences is None:
            return
        recorder = self._occurrences.get_or_create(record.execution_id, record.principal_id)
        recorder.record_start(
            occurrence_key=slot,
            call_key=call_key,
            target_kind="operation",
            target_key=op_key,
            started_epoch_ms=int(time.time() * 1000),
            attempt=attempt,
        )

    def _record_occurrence_finish(
        self,
        record: AdmissionRecord,
        *,
        slot: str,
        call_key: str,
        succeeded: bool,
        exc_caught: BaseException | None,
        error_message: str | None,
    ) -> None:
        if self._occurrences is None:
            return
        recorder = self._occurrences.get_or_create(record.execution_id, record.principal_id)
        status = (
            StepOccurrenceStatus.COMPLETED
            if succeeded
            else (
                StepOccurrenceStatus.CANCELLED
                if isinstance(exc_caught, asyncio.CancelledError)
                else StepOccurrenceStatus.FAILED
            )
        )
        recorder.record_finish(
            occurrence_key=slot,
            call_key=call_key,
            status=status,
            finished_epoch_ms=int(time.time() * 1000),
            error_message=error_message[:512] if error_message else None,
        )

    async def execute_admitted_operation(
        self,
        *,
        execution_id: str,
        call_key: str | None = None,
        attempt: int = 1,
        slot_path: str | None = None,
        operation_key: str | None = None,
        input_data: Mapping[str, JsonValue] | None = None,
        reserved_microusd: int | None = None,
        gateway_url: str | None = None,
        mark_terminal: bool = True,
    ) -> RemoteDispatchResult:
        """Reserve budget, register RE-09 origin, execute via Zero-Vault receiver, & settle."""
        record, resolved_slot, resolved_op, resolved_cfg = await self._load_verified_step(
            execution_id, slot_path=slot_path, operation_key=operation_key
        )
        effective_call_key = call_key or resolved_slot
        ledger_key, owns_ledger = await self._reserve_budget_if_needed(
            record,
            call_key=effective_call_key,
            attempt=attempt,
            reserved_microusd=reserved_microusd,
        )
        dispatch_key, reg, origin, request = build_dispatch_inputs(
            namespace=self._namespace,
            receiver_target=self._receiver_target,
            record=record,
            call_key=effective_call_key,
            attempt=attempt,
            resolved_slot=resolved_slot,
            resolved_op=resolved_op,
            resolved_cfg=resolved_cfg,
            input_data=input_data,
            gateway_url=gateway_url,
        )
        self._record_occurrence_start(
            record,
            slot=resolved_slot,
            call_key=effective_call_key,
            op_key=resolved_op,
            attempt=attempt,
        )
        await self._envelope_provider.register_dispatch(dispatch_key, reg)
        outcome: InvocationOutcome | None = None
        exc_caught: BaseException | None = None
        try:
            outcome = await self._service.execute_with_origin(request, origin=origin)
        except BaseException as exc:
            exc_caught = exc
        finally:
            succeeded, out, err, usage_reports, cost_uusd, tok_count = (
                await self._finalize_dispatch(
                    record=record,
                    dispatch_key=dispatch_key,
                    ledger_key=ledger_key,
                    owns_ledger_key=owns_ledger,
                    outcome=outcome,
                    exc_caught=exc_caught,
                    mark_terminal=mark_terminal,
                )
            )
            self._record_occurrence_finish(
                record,
                slot=resolved_slot,
                call_key=effective_call_key,
                succeeded=succeeded,
                exc_caught=exc_caught,
                error_message=err,
            )
        if exc_caught is not None:
            raise exc_caught
        return RemoteDispatchResult(
            execution_id=record.execution_id,
            call_key=effective_call_key,
            attempt=attempt,
            operation_key=resolved_op,
            succeeded=succeeded,
            output=out,
            error_message=err,
            usage=usage_reports,
            settled_cost_microusd=cost_uusd,
            settled_tokens=tok_count,
        )
