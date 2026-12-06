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
    evaluate_delivery_failure,
)
from lumora.operations.context import ApprovalHandler
from lumora.programs.errors import ProgramExecutionError, ProgramValidationError
from lumora.sdk import (
    ApprovalPolicy,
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
    Slot,
)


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
    needs_approval = binding.approval_policy is ApprovalPolicy.REQUIRED or (
        binding.approval_policy is ApprovalPolicy.ON_UNSAFE and effects is not Effects.PURE
    )
    if not needs_approval:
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
    if slot_contract is None or slot_contract == "lumora.json@1":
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
) -> JsonValue:
    """Execute one local OperationBinding under RE-10 delivery/reconcile rules."""
    desc = catalog.operation(binding.operation_key)
    attempt = 1
    while True:
        call = CallInfo(
            root_execution_id=root_execution_id,
            execution_id=execution_id,
            call_key=call_key,
            attempt=attempt,
            occurrence_key=occ_key,
        )
        ctx = LocalOperationContext(call, approval_handler=approval_handler)
        try:
            coro = invoker.invoke(
                binding.operation_key,
                config=binding.config,
                input_data=input_dict,
                call=call,
                owner_id=owner_id,
                placement=placement,
                host_ports=host_ports,
                context=ctx,
            )
            res = (
                await asyncio.wait_for(coro, timeout=timeout_seconds)
                if timeout_seconds is not None
                else await coro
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
                assert dec.next_attempt is not None
                if dec.backoff_seconds is not None and dec.backoff_seconds > 0:
                    await sleep_fn(dec.backoff_seconds)
                attempt = dec.next_attempt
                continue
            if dec.action is DeliveryAction.RECONCILE:
                rec = await invoker.reconcile(
                    binding.operation_key,
                    config=binding.config,
                    input_data=input_dict,
                    call=call,
                    owner_id=owner_id,
                    placement=placement,
                    host_ports=host_ports,
                )
                if rec.outcome is ReconcileOutcome.SUCCEEDED:
                    return rec.output
                raise OperationOutcomeUnknownError(dec.failure) from None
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
