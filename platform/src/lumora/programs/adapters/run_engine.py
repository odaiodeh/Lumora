"""Run Engine ProgramRuntime adapter over CoordinationOperations (no external graph engine)."""

import asyncio
import inspect
from collections.abc import Callable, Mapping
from typing import Any

from pydantic import BaseModel, JsonValue, ValidationError
from runengine.coordination import RunRequest
from runengine.coordination.ports import CoordinationOperations
from runengine.invocation.models import InvocationRequest

from lumora.catalog import Catalog
from lumora.programs.adapters.run_engine_support import (
    PinnedChildRevision,
    PinnedOperationDelivery,
    TrackedChildHandle,
    execute_budgeted_re10,
)
from lumora.programs.blobs import BlobStore, InMemoryBlobStore
from lumora.programs.call_support import (
    adapt_slot_input,
    adapt_slot_output,
    resolve_slot_adapter,
    to_json_dict,
    unwrap_slot,
)
from lumora.programs.errors import (
    ProgramAccessError,
    ProgramExecutionError,
    ProgramValidationError,
    format_validation_error,
)
from lumora.programs.occurrences import OccurrenceRecorder, StepOccurrenceStatus
from lumora.programs.ports import ExecutionBudgetHook
from lumora.sdk import (
    CallBinding,
    ChildExecutionHandle,
    Effects,
    ProgramBinding,
    ProgramCallOptions,
    ProgramSlot,
    ReconcileOutcome,
    ReconcileResult,
    RetryPolicy,
    Slot,
    StreamDelivery,
)

type OperationWorkerCallable = Callable[..., Any]


class RunEngineProgramRuntime:
    """Deterministic ProgramRuntime backed by Run Engine CoordinationOperations (Temporal-safe)."""

    def __init__(
        self,
        operations: CoordinationOperations,
        *,
        catalog: Catalog,
        operation_worker: OperationWorkerCallable,
        child_coordinator_entrypoint: Callable[..., Any],
        reconcile_worker: OperationWorkerCallable | None = None,
        blob_store: BlobStore | None = None,
        root_execution_id: str | None = None,
        pinned_revisions: Mapping[str, PinnedChildRevision] | None = None,
        pinned_operation_delivery: Mapping[str, PinnedOperationDelivery] | None = None,
        budget_hook: ExecutionBudgetHook | None = None,
        admission_id: str | None = None,
        placement: str = "trusted",
        owner_id: str = "system",
    ) -> None:
        self._ops = operations
        self._catalog = catalog
        self._operation_worker = operation_worker
        self._reconcile_worker = reconcile_worker
        self._child_entrypoint = child_coordinator_entrypoint
        self._blob_store: BlobStore = blob_store if blob_store is not None else InMemoryBlobStore()
        self._root_execution_id = root_execution_id or operations.run_id
        self._pinned_revisions = dict(pinned_revisions or {})
        self._pinned_delivery = dict(pinned_operation_delivery or {})
        self._budget_hook = budget_hook
        self._admission_id = admission_id
        self._placement = placement
        self._owner_id = owner_id
        self._call_seq = 0
        self._occurrences = OccurrenceRecorder(operations.run_id)

    @property
    def execution_id(self) -> str:
        return self._ops.run_id

    @property
    def root_execution_id(self) -> str:
        return self._root_execution_id

    @property
    def catalog(self) -> Catalog:
        return self._catalog

    @property
    def occurrences(self) -> OccurrenceRecorder:
        return self._occurrences

    async def record_child_finish(
        self,
        *,
        occurrence_key: str,
        call_key: str,
        status: StepOccurrenceStatus,
        child_execution_id: str,
        error_message: str | None = None,
    ) -> None:
        self._occurrences.record_finish(
            occurrence_key=occurrence_key,
            call_key=call_key,
            status=status,
            finished_epoch_ms=self.now_epoch_ms(),
            child_execution_id=child_execution_id,
            error_message=error_message,
        )
        await self._publish_occurrence_snapshot()

    def now_epoch_ms(self) -> int:
        return int(self._ops.now().timestamp() * 1000)

    def _next_keys(self, options: ProgramCallOptions | None) -> tuple[str, str]:
        self._call_seq += 1
        default_key = f"call#{self._call_seq}"
        call_key = options.call_key if options and options.call_key else default_key
        occ_key = options.occurrence_key if options and options.occurrence_key else call_key
        return occ_key, call_key

    async def _publish_occurrence_snapshot(self) -> None:
        items = self._occurrences.all_occurrences()
        await self._ops.publish_snapshot(
            {
                "execution_id": self._ops.run_id,
                "items": [item.model_dump(mode="json") for item in items],
                "next_cursor": self._occurrences.latest_cursor or None,
                "total": len(items),
                "has_more": False,
            }
        )

    def _delivery_meta(self, operation_key: str) -> PinnedOperationDelivery:
        pinned = self._pinned_delivery.get(operation_key)
        if pinned is not None:
            return pinned
        desc = self._catalog.operation(operation_key)
        return PinnedOperationDelivery(
            effects=desc.effects, supports_reconcile=desc.supports_reconcile
        )

    def _make_reconcile_fn(
        self,
        *,
        call_key: str,
        worker_kwargs: dict[str, JsonValue],
    ) -> Callable[[int], Any] | None:
        if self._reconcile_worker is None:
            return None
        worker = self._reconcile_worker

        async def _reconcile(attempt: int) -> ReconcileResult:
            req = InvocationRequest.create(
                worker,
                invocation_id=f"{self._ops.run_id}:{call_key}:reconcile:{attempt}",
                kwargs={**worker_kwargs, "attempt": attempt},
                max_attempts=1,
            )
            outcome = await self._ops.execute(req)
            if not outcome.success:
                msg = (
                    outcome.failure.message
                    if outcome.failure is not None
                    else "Reconcile worker failed"
                )
                return ReconcileResult(outcome=ReconcileOutcome.STILL_UNKNOWN, message=msg)
            val = outcome.value
            return val if isinstance(val, ReconcileResult) else ReconcileResult.model_validate(val)

        return _reconcile

    async def _invoke_child_program(
        self,
        slot: Slot[Any] | CallBinding,
        input_data: BaseModel | Mapping[str, JsonValue],
        *,
        options: ProgramCallOptions | None,
    ) -> Any:
        timeout = options.timeout_seconds if options else None
        if self._budget_hook is not None:
            timeout = self._budget_hook.remaining_timeout(timeout)
        handle = await self.start_child(slot, input_data, options=options)  # type: ignore[arg-type]
        if timeout is None:
            return await handle.result()
        try:
            return await asyncio.wait_for(handle.result(), timeout=timeout)
        except TimeoutError:
            await handle.cancel(reason="Child program timed out")
            raise ProgramExecutionError("Child program timed out") from None

    async def invoke(
        self,
        slot: Slot[Any] | CallBinding,
        input_data: BaseModel | Mapping[str, JsonValue],
        *,
        options: ProgramCallOptions | None = None,
    ) -> Any:
        binding, slot_contract = unwrap_slot(slot)
        if isinstance(binding, ProgramBinding):
            return await self._invoke_child_program(slot, input_data, options=options)
        timeout = options.timeout_seconds if options else None
        occ_key, call_key = self._next_keys(options)
        call_budget_hook = (
            await self._budget_hook.with_call_cap(
                scope_key=f"op:{call_key}", max_cost_microusd=options.budget_cap_microusd
            )
            if self._budget_hook is not None
            and options is not None
            and options.budget_cap_microusd is not None
            else self._budget_hook
        )
        shape = self._catalog.evaluate_shape(binding.operation_key, binding.config)
        adapter = resolve_slot_adapter(
            self._catalog, target_contract=shape.contract_key, slot_contract=slot_contract
        )
        adapted_in = adapt_slot_input(self._catalog, adapter, to_json_dict(input_data))
        delivery = self._delivery_meta(binding.operation_key)

        self._occurrences.record_start(
            occurrence_key=occ_key,
            call_key=call_key,
            target_kind="operation",
            target_key=binding.operation_key,
            started_epoch_ms=self.now_epoch_ms(),
        )
        await self._publish_occurrence_snapshot()
        worker_kwargs: dict[str, JsonValue] = {
            "operation_key": binding.operation_key,
            "config": dict(binding.config),
            "input_data": adapted_in,
            "owner_id": self._owner_id,
            "placement_profile": binding.placement_profile,
            "approval_policy": binding.approval_policy.value,
            "call_key": call_key,
            "occurrence_key": occ_key,
            "execution_id": self._ops.run_id,
            "root_execution_id": self._root_execution_id,
        }
        reconcile_fn = (
            self._make_reconcile_fn(call_key=call_key, worker_kwargs=worker_kwargs)
            if delivery.supports_reconcile
            else None
        )
        try:
            result = await execute_budgeted_re10(
                self._ops,
                self._operation_worker,
                call_key=call_key,
                delivery=delivery,
                retry_policy=binding.retry_policy,
                reconcile_fn=reconcile_fn,
                worker_kwargs=worker_kwargs,
                requested_timeout=timeout,
                budget_hook=call_budget_hook,
            )
        except Exception as exc:
            err_msg = format_validation_error(exc) if isinstance(exc, ValidationError) else str(exc)
            self._occurrences.record_finish(
                occurrence_key=occ_key,
                call_key=call_key,
                status=StepOccurrenceStatus.FAILED,
                finished_epoch_ms=self.now_epoch_ms(),
                error_message=err_msg[:512],
            )
            await self._publish_occurrence_snapshot()
            raise
        self._occurrences.record_finish(
            occurrence_key=occ_key,
            call_key=call_key,
            status=StepOccurrenceStatus.COMPLETED,
            finished_epoch_ms=self.now_epoch_ms(),
        )
        await self._publish_occurrence_snapshot()
        return adapt_slot_output(self._catalog, adapter, result)

    def _resolve_pinned_child(
        self, binding: ProgramBinding
    ) -> tuple[str, dict[str, JsonValue], str]:
        if binding.inline_coordinator_key is not None and binding.inline_config is not None:
            return (
                binding.inline_coordinator_key,
                dict(binding.inline_config),
                binding.inline_coordinator_key,
            )
        assert binding.program_id is not None and binding.revision is not None
        rev_key = f"{binding.program_id}@{binding.revision}"
        pinned = self._pinned_revisions.get(rev_key)
        if pinned is None:
            raise ProgramValidationError(
                f"Pinned child revision {rev_key!r} is missing from manifest closure"
            )
        if pinned.owner_id != self._owner_id:
            raise ProgramAccessError(f"Pinned child revision {rev_key!r} belongs to another owner")
        return pinned.coordinator_key, dict(pinned.config), rev_key

    async def start_child(
        self,
        slot: ProgramSlot[Any] | ProgramBinding,
        input_data: BaseModel | Mapping[str, JsonValue],
        *,
        options: ProgramCallOptions | None = None,
    ) -> ChildExecutionHandle[Any]:
        """Start a durable Run Engine child coordination with ZERO auto-retry (K-07)."""
        binding, slot_contract = unwrap_slot(slot)
        if not isinstance(binding, ProgramBinding):
            raise ProgramValidationError("start_child requires ProgramSlot or ProgramBinding")
        if self._budget_hook is not None:
            self._budget_hook.check_deadline()
        coord_key, coord_cfg, target_label = self._resolve_pinned_child(binding)
        coord_desc = self._catalog.coordinator(coord_key)
        adapter = resolve_slot_adapter(
            self._catalog, target_contract=coord_desc.implements, slot_contract=slot_contract
        )
        adapted_in = adapt_slot_input(self._catalog, adapter, to_json_dict(input_data))

        occ_key, call_key = self._next_keys(options)
        effective_hook = self._budget_hook
        if (
            effective_hook is not None
            and options is not None
            and options.budget_cap_microusd is not None
        ):
            effective_hook = await effective_hook.with_call_cap(
                scope_key=f"child:{call_key}", max_cost_microusd=options.budget_cap_microusd
            )
        budget_chain = getattr(effective_hook, "chain", None)
        child_input: dict[str, JsonValue] = {
            "coordinator_key": coord_key,
            "config": coord_cfg,
            "input_data": adapted_in,
            "root_execution_id": self._root_execution_id,
            "parent_execution_id": self._ops.run_id,
            "admission_id": self._admission_id,
            "placement": self._placement,
            "budget_chain": (
                budget_chain.model_dump(mode="json")
                if isinstance(budget_chain, BaseModel)
                else None
            ),
            "owner_id": self._owner_id,
            "pinned_revisions": {
                k: {
                    "coordinator_key": v.coordinator_key,
                    "config": v.config,
                    "owner_id": v.owner_id,
                }
                for k, v in self._pinned_revisions.items()
            },
            "pinned_operation_delivery": {
                k: {"effects": v.effects.value, "supports_reconcile": v.supports_reconcile}
                for k, v in self._pinned_delivery.items()
            },
        }
        req = RunRequest.create(self._child_entrypoint, input=child_input)
        env_imports = dict(binding.environment_imports) or None
        handle = await self._ops.start_child(req, key=call_key, environment_imports=env_imports)
        self._occurrences.record_start(
            occurrence_key=occ_key,
            call_key=call_key,
            target_kind="program",
            target_key=target_label,
            started_epoch_ms=self.now_epoch_ms(),
            child_execution_id=handle.run_id,
        )
        await self._publish_occurrence_snapshot()

        return TrackedChildHandle(
            handle,
            runtime=self,
            occ_key=occ_key,
            call_key=call_key,
            adapter=adapter,
        )

    async def emit_event(
        self,
        event: BaseModel | Mapping[str, JsonValue],
        *,
        delivery: StreamDelivery = StreamDelivery.DURABLE,
        event_type: str | None = None,
    ) -> None:
        name = event_type or (type(event).__name__ if isinstance(event, BaseModel) else "event")
        await self._ops.publish_event(
            name, {"delivery": delivery.value, "payload": to_json_dict(event)}
        )

    async def sleep(self, seconds: float) -> None:
        if self._budget_hook is not None:
            await self._budget_hook.bounded_sleep(seconds, self._ops.sleep)
            return
        if seconds > 0:
            await self._ops.sleep(seconds)

    async def store_blob(self, payload: bytes, *, media_type: str = "application/json") -> str:
        return await self._blob_store.put(payload, media_type=media_type)

    async def load_blob(self, ref: str) -> bytes:
        return await self._blob_store.get(ref)

    async def execute_coordinator(
        self,
        coordinator_key: str,
        config: Mapping[str, JsonValue],
        input_data: Mapping[str, JsonValue],
    ) -> JsonValue:
        impl = self._catalog.runtime_coordinator(coordinator_key)
        cfg_model = self._catalog.runtime_config_model("coordinator", coordinator_key)
        try:
            cfg = cfg_model.model_validate(config)
        except ValidationError as exc:
            raise ProgramValidationError(
                f"Invalid configuration for coordinator {coordinator_key!r}: "
                f"{format_validation_error(exc)}"
            ) from None
        fn = getattr(impl, "run", None)
        fn = fn if callable(fn) else impl
        try:
            raw = fn(self, cfg, dict(input_data))
            result = await raw if inspect.isawaitable(raw) else raw
        except ValidationError as exc:
            raise ProgramValidationError(
                f"Invalid input for coordinator {coordinator_key!r}: {format_validation_error(exc)}"
            ) from None
        return result.model_dump(mode="json") if isinstance(result, BaseModel) else result


__all__ = [
    "PinnedChildRevision",
    "PinnedOperationDelivery",
    "RunEngineProgramRuntime",
    "Effects",
    "RetryPolicy",
]
