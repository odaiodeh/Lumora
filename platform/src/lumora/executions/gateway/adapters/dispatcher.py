"""Production Zero-Vault remote execution dispatcher wired to Run Engine RE-09 (M6, S-05)."""

import asyncio
import secrets
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, JsonValue
from runengine.core.enums import DispatchPhase as EngineDispatchPhase
from runengine.core.refs import FunctionRef
from runengine.invocation.envelope import AttemptOrigin
from runengine.invocation.errors import InvocationContractError, InvocationInfrastructureError
from runengine.invocation.models import InvocationOutcome, InvocationRequest
from runengine.invocation.ports import InvocationExecutor
from runengine.invocation.service import InvocationService

from lumora.admissions.models import AdmissionRecord
from lumora.admissions.ports import AdmissionStore
from lumora.admissions.validation import verify_stored_revision_digest
from lumora.budgets.models import LedgerEntryKey
from lumora.budgets.ports import BudgetLedger
from lumora.executions.gateway.adapters.run_engine_envelope import (
    AttemptDispatchKey,
    AttemptDispatchRegistration,
    LumoraAttemptEnvelopeProvider,
)
from lumora.executions.gateway.adapters.zero_vault_executor import ZeroVaultProcessExecutor
from lumora.executions.gateway.errors import (
    GatewayAccessDeniedError,
    GatewayConflictError,
    GatewayPolicyDeniedError,
    GatewayValidationError,
)
from lumora.executions.gateway.service import AttemptGateway
from lumora.programs.revisions.manifest import RevisionManifest
from lumora.programs.store import ProgramStore
from lumora.sdk import ApprovalPolicy, BudgetReport, DispatchPhase, Effects

DEFAULT_RECEIVER_MODULE = "lumora.bootstrap.receiver"
DEFAULT_RECEIVER_QUALNAME = "invoke_zero_vault_from_run_engine"


class RemoteDispatchResult(BaseModel):
    """Authoritative scrubbed result of one RE-09 remote Zero-Vault operation attempt."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    execution_id: str
    call_key: str
    attempt: int = Field(strict=True, ge=1)
    operation_key: str
    succeeded: bool
    output: JsonValue = None
    error_message: str | None = None
    usage: tuple[BudgetReport, ...] = ()
    settled_cost_microusd: int = Field(default=0, strict=True, ge=0)
    settled_tokens: int = Field(default=0, strict=True, ge=0)


def _sum_usage_reports(
    reports: tuple[BudgetReport, ...], raw_value: Any
) -> tuple[tuple[BudgetReport, ...], int, int]:
    """Combine gateway-recorded usage and receiver-returned OperationAttemptResult.usage."""
    effective = reports
    if (
        not effective
        and isinstance(raw_value, Mapping)
        and isinstance(raw_value.get("usage"), list)
    ):
        effective = tuple(
            BudgetReport.model_validate(item)
            for item in raw_value["usage"]
            if isinstance(item, Mapping)
        )
    cost = sum(r.cost_microusd for r in effective)
    tokens = sum(r.input_tokens + r.output_tokens for r in effective)
    return effective, cost, tokens


def _extract_step_binding(
    step: Mapping[str, Any],
) -> tuple[str | None, Mapping[str, Any], str | None]:
    binding = step.get("binding")
    if isinstance(binding, Mapping) and isinstance(binding.get("operation_key"), str):
        raw_cfg = binding.get("config")
        approval = binding.get("approval_policy")
        return (
            binding["operation_key"],
            raw_cfg if isinstance(raw_cfg, Mapping) else {},
            str(approval) if approval is not None else None,
        )
    step_op = step.get("operation")
    raw_cfg = step.get("config")
    approval = step.get("approval_policy")
    return (
        step_op if isinstance(step_op, str) else None,
        raw_cfg if isinstance(raw_cfg, Mapping) else {},
        str(approval) if approval is not None else None,
    )


def _resolve_pinned_step(
    *,
    program_config: Mapping[str, JsonValue],
    manifest: RevisionManifest,
    slot_path: str | None,
    operation_key: str | None,
) -> tuple[str, str, dict[str, JsonValue]]:
    """Resolve authoritative published (slot_path, operation_key, config); forbid overrides."""
    manifest_ops = {op.slot_path: op for op in manifest.operation_bindings}
    raw_steps = program_config.get("steps")
    if isinstance(raw_steps, list):
        for idx, step in enumerate(raw_steps):
            if not isinstance(step, Mapping):
                continue
            step_op, step_cfg, approval_policy = _extract_step_binding(step)
            if step_op is None:
                continue
            canonical_slot = f"steps[{idx}].binding"
            if canonical_slot not in manifest_ops and f"steps[{idx}]" in manifest_ops:
                canonical_slot = f"steps[{idx}]"
            step_slots = {f"steps[{idx}]", f"steps[{idx}].binding", canonical_slot}
            matched = (slot_path is not None and slot_path in step_slots) or (
                slot_path is None and operation_key is not None and step_op == operation_key
            )
            if matched or (slot_path is None and operation_key is None and len(raw_steps) == 1):
                if operation_key is not None and step_op != operation_key:
                    raise GatewayValidationError(
                        f"slot_path {slot_path!r} binds {step_op!r}, not {operation_key!r}"
                    )
                pinned_op = manifest_ops.get(canonical_slot)
                policy_val = approval_policy.lower() if approval_policy else ""
                needs_approval = policy_val == ApprovalPolicy.REQUIRED.value or (
                    policy_val == ApprovalPolicy.ON_UNSAFE.value
                    and (pinned_op is None or pinned_op.effects is not Effects.PURE)
                )
                if needs_approval:
                    raise GatewayPolicyDeniedError(
                        f"Step {canonical_slot!r} requires approval ({policy_val}) via "
                        "ProgramRuntime; direct remote dispatch is denied"
                    )
                return canonical_slot, step_op, dict(step_cfg)
    if len(manifest.operation_bindings) == 1:
        only = manifest.operation_bindings[0]
        if operation_key is not None and only.operation_key != operation_key:
            raise GatewayAccessDeniedError(
                f"Operation {operation_key!r} is not pinned in admitted RevisionManifest"
            )
        return only.slot_path, only.operation_key, {}
    raise GatewayValidationError(
        "Remote dispatch requires explicit slot_path or operation_key matching the pinned revision"
    )


def _build_dispatch_inputs(
    *,
    namespace: str,
    receiver_target: FunctionRef,
    record: AdmissionRecord,
    call_key: str,
    attempt: int,
    resolved_slot: str,
    resolved_op: str,
    resolved_cfg: Mapping[str, JsonValue],
    input_data: Mapping[str, JsonValue] | None,
    gateway_url: str | None,
) -> tuple[AttemptDispatchKey, AttemptDispatchRegistration, AttemptOrigin, InvocationRequest]:
    deadline_ms = record.budget.deadline_epoch_ms if record.budget is not None else None
    dispatch_key = AttemptDispatchKey(
        namespace=namespace,
        workflow_id=f"{record.execution_id}:{call_key}",
        run_id=f"{record.execution_id}:{call_key}:{attempt}:{secrets.token_hex(6)}",
        generation=str(attempt),
    )
    reg = AttemptDispatchRegistration(
        execution_id=record.execution_id,
        call_key=call_key,
        slot_path=resolved_slot,
        operation_key=resolved_op,
        lumora_attempt=attempt,
        deadline_epoch_ms=deadline_ms,
        gateway_url=gateway_url,
    )
    origin = AttemptOrigin(
        namespace=dispatch_key.namespace,
        workflow_id=dispatch_key.workflow_id,
        run_id=dispatch_key.run_id,
        generation=dispatch_key.generation,
        attempt=attempt,
        deadline=(
            datetime.fromtimestamp(deadline_ms / 1000.0, tz=UTC)
            if deadline_ms is not None
            else None
        ),
    )
    request = InvocationRequest(
        invocation_id=dispatch_key.run_id,
        function=receiver_target,
        attempt=attempt,
        max_attempts=1,
        kwargs={
            "operation_key": resolved_op,
            "config": dict(resolved_cfg),
            "input_data": dict(input_data or {}),
            "owner_id": record.program_owner_id,
            "occurrence_key": resolved_slot,
        },
    )
    return dispatch_key, reg, origin, request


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
        executor: InvocationExecutor | None = None,
        receiver_fn: Callable[..., Any] | None = None,
        default_namespace: str = "lumora-remote",
    ) -> None:
        self._admissions = admission_store
        self._programs = program_store
        self._gateway = gateway
        self._envelope_provider = envelope_provider
        self._budgets = budget_ledger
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
        usage_reports, cost_uusd, tok_count = _sum_usage_reports(gw_usage, raw_val)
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
        resolved_slot, resolved_op, resolved_cfg = _resolve_pinned_step(
            program_config=revision.config,
            manifest=manifest,
            slot_path=slot_path,
            operation_key=operation_key,
        )
        effective_call_key = call_key or resolved_slot
        ledger_key, owns_ledger = await self._reserve_budget_if_needed(
            record,
            call_key=effective_call_key,
            attempt=attempt,
            reserved_microusd=reserved_microusd,
        )
        dispatch_key, reg, origin, request = _build_dispatch_inputs(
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
