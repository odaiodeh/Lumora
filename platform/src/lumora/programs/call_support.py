"""Shared ProgramRuntime helpers for Slot adapters, placement, approval, and JSON conversion."""

import asyncio
from collections.abc import Callable, Mapping
from typing import Any

from pydantic import BaseModel, JsonValue

from lumora.catalog import Catalog
from lumora.operations import (
    DeliveryAction,
    ExecutionPlacement,
    LocalOperationContext,
    MediationContainmentError,
    OperationExecutionError,
    OperationInvoker,
    OperationOutcomeUnknownError,
    OperationReconciliationError,
    OperationValidationError,
    evaluate_delivery_failure,
)
from lumora.operations.context import ApprovalHandler
from lumora.programs.errors import ProgramExecutionError, ProgramValidationError
from lumora.programs.ports import ExecutionBudgetHook
from lumora.sdk import (
    ApprovalRequest,
    CallBinding,
    CallInfo,
    ContractAdapter,
    DispatchPhase,
    Effects,
    ExecutionFailure,
    FailureKind,
    OperationBinding,
    ProgramBinding,
    ReconcileOutcome,
    ReconcileResult,
    Slot,
)

JSON_CONTRACT_KEY = "lumora.json@1"


def unwrap_slot(slot_or_binding: Slot[Any] | CallBinding) -> tuple[CallBinding, str | None]:
    """Return (CallBinding, declared_slot_contract_key_or_None)."""
    if isinstance(slot_or_binding, Slot):
        return slot_or_binding.binding, slot_or_binding.contract_key
    if isinstance(slot_or_binding, (OperationBinding, ProgramBinding)):
        return slot_or_binding, None
    raise ProgramValidationError(
        f"Expected Slot or CallBinding, got {type(slot_or_binding).__name__}"
    )


def to_json_dict(data: BaseModel | Mapping[str, JsonValue]) -> dict[str, JsonValue]:
    if isinstance(data, BaseModel):
        dumped = data.model_dump(mode="json")
        return dumped if isinstance(dumped, dict) else {"value": dumped}
    return dict(data)


def enforce_binding_placement(
    binding: OperationBinding,
    *,
    runtime_placement: ExecutionPlacement,
) -> ExecutionPlacement:
    """Host-owned placement: a binding may never self-upgrade trusted to sandboxed (S-01)."""
    if binding.placement_profile == "sandboxed" and runtime_placement is not (
        ExecutionPlacement.SANDBOXED
    ):
        raise MediationContainmentError(
            f"Operation {binding.operation_key!r} requires sandboxed placement, "
            "but runtime is executing in trusted placement"
        )
    return runtime_placement


async def enforce_binding_approval(
    binding: OperationBinding,
    *,
    effects: Effects,
    approval_handler: ApprovalHandler | None,
    execution_id: str,
    call_key: str,
) -> None:
    """Enforce OperationBinding.approval_policy fail-closed before dispatch."""
    if not binding.approval_policy.requires_approval(effects):
        return
    if approval_handler is None:
        raise ProgramExecutionError(
            f"Operation {binding.operation_key!r} requires approval "
            f"(policy={binding.approval_policy.value}), but no approval handler is configured"
        )
    decision = await approval_handler(
        ApprovalRequest(
            action=f"operation:{binding.operation_key}",
            summary=f"Approve execution of {binding.operation_key}",
            arguments={"operation_key": binding.operation_key, "call_key": call_key},
            idempotency_key=f"{execution_id}:{call_key}",
        )
    )
    if not decision.approved:
        raise ProgramExecutionError(
            f"Approval denied for operation {binding.operation_key!r}: {decision.reason}"
        )


class LocalChildHandle:
    """Durable-style ChildExecutionHandle for in-process ProgramSlot invocations (K-07)."""

    def __init__(
        self,
        execution_id: str,
        task: asyncio.Task[Any],
        *,
        on_cancel: Any = None,
    ) -> None:
        self._execution_id = execution_id
        self._task = task
        self._on_cancel = on_cancel

    @property
    def execution_id(self) -> str:
        return self._execution_id

    async def result(self) -> Any:
        return await self._task

    async def cancel(self, *, reason: str = "") -> None:
        if not self._task.done():
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            if callable(self._on_cancel):
                self._on_cancel(reason)


def resolve_slot_adapter(
    catalog: Catalog,
    *,
    target_contract: str,
    slot_contract: str | None,
) -> ContractAdapter | None:
    """Return ContractAdapter if slot_contract requires adaptation, or raise if incompatible."""
    if slot_contract is None or slot_contract == JSON_CONTRACT_KEY:
        return None
    if catalog.contract_satisfies(target_contract, slot_contract):
        return None
    adapter = catalog.find_adapter(target_contract, slot_contract)
    if adapter is None:
        raise ProgramValidationError(
            f"Callable contract {target_contract!r} does not satisfy slot contract "
            f"{slot_contract!r} and no ContractAdapter is registered"
        )
    return adapter


def adapt_slot_input(
    catalog: Catalog,
    adapter: ContractAdapter | None,
    input_dict: dict[str, JsonValue],
) -> dict[str, JsonValue]:
    if adapter is None:
        return input_dict
    return catalog.adapter_engine.adapt_input(adapter, input_dict)


async def gather_cancel_on_error(coros: list[Any]) -> list[Any]:
    """Run coroutines concurrently; cancel & await all surviving tasks on first failure."""
    tasks: list[asyncio.Task[Any]] = [asyncio.create_task(coro) for coro in coros]
    try:
        return list(await asyncio.gather(*tasks))
    except BaseException:
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        raise


def _failure_from_exception(
    operation_key: str, exc: OperationExecutionError | TimeoutError
) -> ExecutionFailure:
    if isinstance(exc, OperationExecutionError):
        return exc.failure
    return ExecutionFailure(
        kind=FailureKind.DEADLINE_EXCEEDED,
        message=f"Operation {operation_key!r} timed out",
        dispatch_phase=DispatchPhase.DISPATCHED,
        retryable=False,
    )


async def _prepare_attempt(
    *, root_execution_id: str, execution_id: str, call_key: str, occ_key: str, attempt: int,
    timeout_seconds: float | None, approval_handler: ApprovalHandler | None,
    budget_hook: ExecutionBudgetHook | None, on_event: Callable[[Any], None] | None = None,
    operation_key: str | None = None,
) -> tuple[CallInfo, LocalOperationContext, float | None]:
    deadline_ms: int | None = None
    attempt_budget = None
    call = CallInfo(
        root_execution_id=root_execution_id, execution_id=execution_id, call_key=call_key,
        attempt=attempt, occurrence_key=occ_key,
        deadline_epoch_ms=budget_hook.deadline_epoch_ms if budget_hook is not None else None,
    )
    if budget_hook is not None:
        budget_hook.check_deadline()
        deadline_ms = budget_hook.deadline_epoch_ms
        await budget_hook.reserve(execution_id=execution_id, call_key=call_key, attempt=attempt)
        try:
            attempt_budget = budget_hook.make_attempt_budget_port(
                execution_id=execution_id, call_key=call_key, attempt=attempt
            )
            effective_timeout = budget_hook.remaining_timeout(timeout_seconds)
        except BaseException:
            await _settle_failure(budget_hook, call=call, dispatch_phase=DispatchPhase.PRE_DISPATCH)
            raise
    else:
        effective_timeout = timeout_seconds
    call = call.model_copy(update={"deadline_epoch_ms": deadline_ms})
    bind = getattr(approval_handler, "bind_attempt", None)
    eff_approval = (
        bind(call, operation_key=operation_key)
        if callable(bind) and operation_key is not None
        else approval_handler
    )
    ctx = LocalOperationContext(
        call, approval_handler=eff_approval, budget_port=attempt_budget, on_event=on_event
    )
    return call, ctx, effective_timeout


async def _settle_success(
    budget_hook: ExecutionBudgetHook | None, *, call: CallInfo, usage: tuple[Any, ...]
) -> None:
    if budget_hook is None:
        return
    actual_cost = sum(int(r.cost_microusd) for r in usage)
    actual_tokens = sum(int(r.input_tokens) + int(r.output_tokens) for r in usage)
    await budget_hook.settle(
        execution_id=call.execution_id, call_key=call.call_key, attempt=call.attempt,
        succeeded=True, actual_cost_microusd=actual_cost, actual_tokens=actual_tokens,
        dispatch_phase=DispatchPhase.DISPATCHED,
    )


async def finalize_reconcile_result(
    rec: ReconcileResult,
    *,
    original_failure: ExecutionFailure,
    budget_hook: ExecutionBudgetHook | None,
    execution_id: str,
    call_key: str,
    attempt: int,
) -> JsonValue:
    """Reconcile budget hold for terminal SUCCEEDED/FAILED outcomes and return or raise cleanly."""
    if (
        rec.outcome in (ReconcileOutcome.SUCCEEDED, ReconcileOutcome.FAILED)
        and budget_hook is not None
        and (rec.actual_cost_microusd is not None or rec.actual_tokens is not None)
    ):
        await budget_hook.reconcile_hold(
            execution_id=execution_id,
            call_key=call_key,
            attempt=attempt,
            actual_cost_microusd=(
                int(rec.actual_cost_microusd) if rec.actual_cost_microusd is not None else None
            ),
            actual_tokens=int(rec.actual_tokens) if rec.actual_tokens is not None else None,
            receipt_id=f"reconcile:{execution_id}:{call_key}:{attempt}",
        )
    if rec.outcome is ReconcileOutcome.SUCCEEDED:
        return rec.output
    if rec.outcome is ReconcileOutcome.FAILED:
        raise OperationReconciliationError(
            ExecutionFailure(
                kind=FailureKind.EXECUTION_ERROR,
                message=rec.message or original_failure.message,
                dispatch_phase=DispatchPhase.DISPATCHED,
                retryable=False,
            )
        ) from None
    raise OperationOutcomeUnknownError(original_failure) from None


async def _reconcile_local_attempt(
    *,
    invoker: OperationInvoker,
    binding: OperationBinding,
    input_dict: dict[str, JsonValue],
    call: CallInfo,
    attempt_ctx: LocalOperationContext,
    owner_id: str,
    placement: ExecutionPlacement,
    host_ports: Mapping[str, object],
    budget_hook: ExecutionBudgetHook | None,
    failure: ExecutionFailure,
) -> JsonValue:
    rec = await invoker.reconcile(
        binding.operation_key, config=binding.config, input_data=input_dict,
        call=call, owner_id=owner_id, placement=placement, host_ports=host_ports,
        context=LocalOperationContext(call, redactor=attempt_ctx.redactor),
    )
    return await finalize_reconcile_result(
        rec, original_failure=failure, budget_hook=budget_hook,
        execution_id=call.execution_id, call_key=call.call_key, attempt=call.attempt,
    )


async def _settle_failure(
    budget_hook: ExecutionBudgetHook | None, *, call: CallInfo, dispatch_phase: DispatchPhase
) -> None:
    if budget_hook is None:
        return
    await budget_hook.settle(
        execution_id=call.execution_id, call_key=call.call_key, attempt=call.attempt,
        succeeded=False, actual_cost_microusd=None, actual_tokens=0,
        dispatch_phase=dispatch_phase,
    )


async def _run_attempt_once(
    *,
    invoker: OperationInvoker,
    binding: OperationBinding,
    input_dict: dict[str, JsonValue],
    call: CallInfo,
    ctx: LocalOperationContext,
    owner_id: str,
    placement: ExecutionPlacement,
    host_ports: Mapping[str, object],
    eff_timeout: float | None,
    budget_hook: ExecutionBudgetHook | None,
) -> Any:
    """Own one attempt's reservation lifecycle across success, error, validation, and cancel."""
    try:
        coro = invoker.invoke(
            binding.operation_key, config=binding.config, input_data=input_dict,
            call=call, owner_id=owner_id, placement=placement, host_ports=host_ports, context=ctx,
        )
        res = await (asyncio.wait_for(coro, timeout=eff_timeout) if eff_timeout else coro)
    except (OperationValidationError, MediationContainmentError):
        await _settle_failure(budget_hook, call=call, dispatch_phase=DispatchPhase.PRE_DISPATCH)
        raise
    except (OperationExecutionError, TimeoutError) as exc:
        failure = _failure_from_exception(binding.operation_key, exc)
        await _settle_failure(budget_hook, call=call, dispatch_phase=failure.dispatch_phase)
        exceeded = getattr(ctx.budget, "last_exceeded", None)
        if (
            failure.kind is FailureKind.BUDGET_EXCEEDED
            or failure.code in ("BudgetExceededError", "AgentBudgetExceededError")
        ) and isinstance(exceeded, Exception):
            raise exceeded from None
        raise
    except asyncio.CancelledError:
        await _settle_failure(budget_hook, call=call, dispatch_phase=DispatchPhase.UNKNOWN)
        raise
    except BaseException:
        await _settle_failure(budget_hook, call=call, dispatch_phase=DispatchPhase.DISPATCHED)
        raise
    await _settle_success(budget_hook, call=call, usage=res.usage)
    return res


async def run_local_operation_loop(
    *,
    catalog: Catalog,
    invoker: OperationInvoker,
    binding: OperationBinding,
    input_dict: dict[str, JsonValue],
    root_execution_id: str,
    execution_id: str,
    owner_id: str,
    occ_key: str,
    call_key: str,
    placement: ExecutionPlacement,
    host_ports: Mapping[str, object],
    approval_handler: ApprovalHandler | None,
    sleep_fn: Callable[[float], Any],
    events_sink: list[dict[str, JsonValue]],
    timeout_seconds: float | None,
    budget_hook: ExecutionBudgetHook | None = None,
    on_event: Callable[[Any], None] | None = None,
) -> JsonValue:
    """Execute one local OperationBinding under RE-10 delivery/reconcile and B-03 budget rules."""
    desc = catalog.operation(binding.operation_key)
    attempt = 1
    while True:
        call, ctx, eff_timeout = await _prepare_attempt(
            root_execution_id=root_execution_id, execution_id=execution_id, call_key=call_key,
            occ_key=occ_key, attempt=attempt, timeout_seconds=timeout_seconds,
            approval_handler=approval_handler, budget_hook=budget_hook, on_event=on_event,
            operation_key=binding.operation_key,
        )
        try:
            res = await _run_attempt_once(
                invoker=invoker, binding=binding, input_dict=input_dict, call=call, ctx=ctx,
                owner_id=owner_id, placement=placement, host_ports=host_ports,
                eff_timeout=eff_timeout, budget_hook=budget_hook,
            )
            events_sink.extend(dict(ev) for ev in res.events)
            return res.output
        except (OperationExecutionError, TimeoutError) as exc:
            failure = _failure_from_exception(binding.operation_key, exc)
            dec = evaluate_delivery_failure(
                effects=desc.effects,
                policy=binding.retry_policy,
                attempt=attempt,
                failure=failure,
                supports_reconcile=desc.supports_reconcile,
            )
            if dec.action in (DeliveryAction.RETRY_PRE_DISPATCH, DeliveryAction.RETRY_SAFE):
                if dec.next_attempt is None:
                    raise OperationOutcomeUnknownError(dec.failure) from None
                if dec.backoff_seconds and dec.backoff_seconds > 0:
                    if budget_hook is not None:
                        await budget_hook.bounded_sleep(dec.backoff_seconds, sleep_fn)
                    else:
                        await sleep_fn(dec.backoff_seconds)
                attempt = dec.next_attempt
                continue
            if dec.action is DeliveryAction.RECONCILE:
                return await _reconcile_local_attempt(
                    invoker=invoker, binding=binding, input_dict=input_dict, call=call,
                    attempt_ctx=ctx, owner_id=owner_id, placement=placement,
                    host_ports=host_ports, budget_hook=budget_hook, failure=dec.failure,
                )
            if dec.action is DeliveryAction.OUTCOME_UNKNOWN:
                raise OperationOutcomeUnknownError(dec.failure) from None
            if isinstance(exc, TimeoutError):
                raise OperationExecutionError(failure) from None
            raise


def adapt_slot_output(
    catalog: Catalog,
    adapter: ContractAdapter | None,
    result: JsonValue,
) -> JsonValue:
    if adapter is None:
        return result
    out_map = dict(result) if isinstance(result, Mapping) else {"value": result}
    return catalog.adapter_engine.adapt_output(adapter, out_map)
