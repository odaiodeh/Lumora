"""Unified LocalProgramRuntime backing lumora.graph@1 and Python coordinators (K-05, K-07)."""

import asyncio
import inspect
import time
import uuid
from collections.abc import Callable, Mapping
from typing import Any

from pydantic import BaseModel, JsonValue, ValidationError

from lumora.catalog import Catalog
from lumora.operations import ExecutionPlacement, OperationInvoker
from lumora.operations.context import ApprovalHandler
from lumora.operations.errors import OperationError
from lumora.programs.blobs import BlobStore, InMemoryBlobStore
from lumora.programs.call_support import (
    LocalChildHandle,
    adapt_slot_input,
    adapt_slot_output,
    enforce_binding_approval,
    enforce_binding_placement,
    resolve_slot_adapter,
    run_local_operation_loop,
    to_json_dict,
    unwrap_slot,
)
from lumora.programs.errors import (
    ProgramExecutionError,
    ProgramValidationError,
    format_validation_error,
)
from lumora.programs.occurrences import (
    OccurrenceRecorder,
    OccurrenceRegistry,
    StepOccurrenceStatus,
)
from lumora.programs.ports import ExecutionBudgetHook
from lumora.programs.store import ProgramStore, require_owned_revision
from lumora.sdk import (
    CallBinding,
    ChildExecutionHandle,
    OperationBinding,
    ProgramBinding,
    ProgramCallOptions,
    ProgramSlot,
    Slot,
    StreamDelivery,
)


class LocalProgramRuntime:
    """In-process deterministic ProgramRuntime with OccurrenceRecorder, BlobStore, and RE-10."""

    def __init__(
        self,
        catalog: Catalog,
        invoker: OperationInvoker,
        *,
        owner_id: str,
        program_store: ProgramStore | None = None,
        execution_id: str | None = None,
        root_execution_id: str | None = None,
        placement: ExecutionPlacement = ExecutionPlacement.TRUSTED,
        host_ports: Mapping[str, object] | None = None,
        approval_handler: ApprovalHandler | None = None,
        environment_bindings: Mapping[str, str] | None = None,
        blob_store: BlobStore | None = None,
        budget_hook: ExecutionBudgetHook | None = None,
        occurrence_registry: OccurrenceRegistry | None = None,
        occurrence_owner_id: str | None = None,
        clock_ms: Callable[[], int] | None = None,
        max_depth: int = 16,
        depth: int = 0,
    ) -> None:
        if not owner_id.strip():
            raise ProgramValidationError("LocalProgramRuntime requires a non-empty owner_id")
        self._catalog = catalog
        self._invoker = invoker
        self._owner_id = owner_id
        self._program_store = program_store
        self._execution_id = execution_id or f"exec-{uuid.uuid4().hex[:12]}"
        self._root_execution_id = root_execution_id or self._execution_id
        self._placement = placement
        self._host_ports = dict(host_ports or {})
        self._approval_handler = approval_handler
        self._environment_bindings = dict(environment_bindings or {})
        self._blob_store: BlobStore = blob_store if blob_store is not None else InMemoryBlobStore()
        self._budget_hook = budget_hook
        self._occurrence_registry = occurrence_registry
        self._occurrence_owner_id = occurrence_owner_id or owner_id
        self._clock_ms = clock_ms or (lambda: int(time.time() * 1000))
        self._max_depth = max_depth
        self._depth = depth
        self._call_seq = 0
        self._events: list[dict[str, JsonValue]] = []
        self._occurrences = OccurrenceRecorder(self._execution_id)
        if self._occurrence_registry is not None:
            self._occurrence_registry.register(
                self._execution_id, self._occurrence_owner_id, self._occurrences
            )
        self._children: dict[str, LocalProgramRuntime] = {}

    @property
    def execution_id(self) -> str:
        return self._execution_id

    @property
    def root_execution_id(self) -> str:
        return self._root_execution_id

    @property
    def occurrences(self) -> OccurrenceRecorder:
        return self._occurrences

    @property
    def child_runtimes(self) -> Mapping[str, LocalProgramRuntime]:
        return dict(self._children)

    @property
    def environment_bindings(self) -> Mapping[str, str]:
        return dict(self._environment_bindings)

    @property
    def events(self) -> tuple[dict[str, JsonValue], ...]:
        return tuple(self._events)

    def now_epoch_ms(self) -> int:
        return int(self._clock_ms())

    def _next_keys(self, options: ProgramCallOptions | None) -> tuple[str, str]:
        self._call_seq += 1
        default_key = f"call#{self._call_seq}"
        call_key = options.call_key if options and options.call_key else default_key
        occ_key = options.occurrence_key if options and options.occurrence_key else call_key
        return occ_key, call_key

    async def execute_coordinator(
        self,
        coordinator_key: str,
        config: Mapping[str, JsonValue],
        input_data: BaseModel | Mapping[str, JsonValue],
    ) -> JsonValue:
        """Execute a @coordinator_type directly on this ProgramRuntime."""
        impl = self._catalog.runtime_coordinator(coordinator_key)
        cfg_model = self._catalog.runtime_config_model("coordinator", coordinator_key)
        try:
            cfg = cfg_model.model_validate(config)
        except ValidationError as exc:
            raise ProgramValidationError(
                f"Invalid configuration for coordinator {coordinator_key!r}: "
                f"{format_validation_error(exc)}"
            ) from None
        run_fn = getattr(impl, "run", None)
        fn = run_fn if callable(run_fn) else impl
        if not callable(fn):
            raise ProgramValidationError(f"Coordinator {coordinator_key!r} is not callable")
        declared = getattr(cfg, "environments", None)
        if isinstance(declared, Mapping):
            for env_name in declared:
                self._environment_bindings.setdefault(
                    str(env_name), f"{self._execution_id}:{env_name}"
                )
        try:
            raw = fn(self, cfg, to_json_dict(input_data))
            result = await raw if inspect.isawaitable(raw) else raw
        except ValidationError as exc:
            raise ProgramValidationError(
                f"Invalid input for coordinator {coordinator_key!r}: {format_validation_error(exc)}"
            ) from None
        return result.model_dump(mode="json") if isinstance(result, BaseModel) else result

    def _finish_occurrence(
        self, occ_key: str, call_key: str, status: StepOccurrenceStatus,
        *, child_id: str | None = None, error: str | None = None,
    ) -> None:
        self._occurrences.record_finish(
            occurrence_key=occ_key, call_key=call_key, status=status,
            finished_epoch_ms=self.now_epoch_ms(), child_execution_id=child_id,
            error_message=error[:512] if error else None,
        )

    async def _run_tracked(
        self, *, occ_key: str, call_key: str, coro: Any, child_execution_id: str | None = None
    ) -> JsonValue:
        try:
            out = await coro
        except asyncio.CancelledError:
            self._finish_occurrence(
                occ_key, call_key, StepOccurrenceStatus.CANCELLED, child_id=child_execution_id
            )
            raise
        except Exception as exc:
            err = (
                format_validation_error(exc)
                if isinstance(exc, ValidationError)
                else str(exc)
                if isinstance(exc, (OperationError, ProgramExecutionError, ProgramValidationError))
                else "Step execution failed due to an internal error"
            )
            self._finish_occurrence(
                occ_key, call_key, StepOccurrenceStatus.FAILED, child_id=child_execution_id,
                error=err,
            )
            raise
        self._finish_occurrence(
            occ_key, call_key, StepOccurrenceStatus.COMPLETED, child_id=child_execution_id
        )
        return out

    async def _invoke_operation(
        self,
        binding: OperationBinding,
        input_dict: dict[str, JsonValue],
        *,
        slot_contract: str | None,
        occ_key: str,
        call_key: str,
        timeout_seconds: float | None,
        budget_cap_microusd: int | None = None,
        environment: str | None = None,
    ) -> JsonValue:
        target_env = environment or binding.environment
        if target_env is not None and target_env not in self._environment_bindings:
            raise ProgramValidationError(
                f"Operation {binding.operation_key!r} targets undeclared environment {target_env!r}"
            )
        desc = self._catalog.operation(binding.operation_key)
        shape = self._catalog.evaluate_shape(binding.operation_key, binding.config)
        adapter = resolve_slot_adapter(
            self._catalog, target_contract=shape.contract_key, slot_contract=slot_contract
        )
        placement = enforce_binding_placement(binding, runtime_placement=self._placement)
        await enforce_binding_approval(
            binding,
            effects=desc.effects,
            approval_handler=self._approval_handler,
            execution_id=self._execution_id,
            call_key=call_key,
        )
        adapted_in = adapt_slot_input(self._catalog, adapter, input_dict)
        call_budget_hook = (
            await self._budget_hook.with_call_cap(
                scope_key=f"op:{call_key}", max_cost_microusd=budget_cap_microusd
            )
            if self._budget_hook is not None and budget_cap_microusd is not None
            else self._budget_hook
        )
        self._occurrences.record_start(
            occurrence_key=occ_key, call_key=call_key, target_kind="operation",
            target_key=binding.operation_key, started_epoch_ms=self.now_epoch_ms(),
        )
        op_coro = run_local_operation_loop(
            catalog=self._catalog, invoker=self._invoker, binding=binding, input_dict=adapted_in,
            root_execution_id=self._root_execution_id, execution_id=self._execution_id,
            owner_id=self._owner_id, occ_key=occ_key, call_key=call_key, placement=placement,
            host_ports=self._host_ports, approval_handler=self._approval_handler,
            sleep_fn=self.sleep, events_sink=self._events, timeout_seconds=timeout_seconds,
            budget_hook=call_budget_hook,
            on_event=lambda ev: self._occurrences.record_event(
                event_type=ev.event_type, delivery=ev.delivery, payload=ev.payload,
                emitted_epoch_ms=self.now_epoch_ms(), occurrence_key=occ_key, call_key=call_key,
            ),
        )
        if call_budget_hook is not None:
            async with call_budget_hook.track_task():
                raw_out = await self._run_tracked(occ_key=occ_key, call_key=call_key, coro=op_coro)
        else:
            raw_out = await self._run_tracked(occ_key=occ_key, call_key=call_key, coro=op_coro)
        return adapt_slot_output(self._catalog, adapter, raw_out)

    async def _resolve_program_target(
        self,
        binding: ProgramBinding,
    ) -> tuple[str, dict[str, JsonValue], str]:
        if binding.inline_coordinator_key is not None and binding.inline_config is not None:
            return (
                binding.inline_coordinator_key,
                dict(binding.inline_config),
                binding.inline_coordinator_key,
            )
        if binding.program_id is None or binding.revision is None:
            raise ProgramValidationError("ProgramBinding must specify program_id and revision")
        if self._program_store is None:
            raise ProgramValidationError(
                "Pinned ProgramBinding requires a ProgramStore on ProgramRuntime"
            )
        rev = await require_owned_revision(
            self._program_store,
            binding.program_id,
            binding.revision,
            owner_id=self._owner_id,
        )
        return rev.coordinator_key, dict(rev.config), f"{rev.program_id}@{rev.revision}"

    def _create_child_runtime(
        self, *, child_exec_id: str, imported_envs: Mapping[str, str],
        child_budget_hook: ExecutionBudgetHook | None,
    ) -> LocalProgramRuntime:
        child_rt = LocalProgramRuntime(
            self._catalog, self._invoker, owner_id=self._owner_id,
            program_store=self._program_store, execution_id=child_exec_id,
            root_execution_id=self._root_execution_id, placement=self._placement,
            host_ports=self._host_ports, approval_handler=self._approval_handler,
            environment_bindings=imported_envs, blob_store=self._blob_store,
            budget_hook=child_budget_hook, occurrence_registry=self._occurrence_registry,
            occurrence_owner_id=self._occurrence_owner_id, clock_ms=self._clock_ms,
            max_depth=self._max_depth, depth=self._depth + 1,
        )
        self._children[child_exec_id] = child_rt
        return child_rt

    async def start_child(
        self,
        slot: ProgramSlot[Any] | ProgramBinding,
        input_data: BaseModel | Mapping[str, JsonValue],
        *,
        options: ProgramCallOptions | None = None,
    ) -> ChildExecutionHandle[Any]:
        """Start a child Program (pinned or inline) with ZERO auto-retry and environment_imports."""
        binding, slot_contract = unwrap_slot(slot)
        if not isinstance(binding, ProgramBinding):
            raise ProgramValidationError("start_child requires ProgramSlot or ProgramBinding")
        if self._depth >= self._max_depth:
            raise ProgramExecutionError(
                f"Program nesting depth exceeded max_depth={self._max_depth}"
            )

        coord_key, coord_cfg, target_label = await self._resolve_program_target(binding)
        coord_desc = self._catalog.coordinator(coord_key)
        adapter = resolve_slot_adapter(
            self._catalog, target_contract=coord_desc.implements, slot_contract=slot_contract
        )
        adapted_in = adapt_slot_input(self._catalog, adapter, to_json_dict(input_data))
        occ_key, call_key = self._next_keys(options)
        child_exec_id = f"{self._execution_id}:{call_key}"
        imported_envs = {
            child_name: self._environment_bindings.get(parent_name, parent_name)
            for child_name, parent_name in binding.environment_imports.items()
        }
        child_budget_hook = (
            self._budget_hook.for_child(child_exec_id)
            if self._budget_hook is not None
            else None
        )
        if (
            child_budget_hook is not None
            and options is not None
            and options.budget_cap_microusd is not None
        ):
            child_budget_hook = await child_budget_hook.with_call_cap(
                scope_key=f"child:{call_key}", max_cost_microusd=options.budget_cap_microusd
            )
        child_rt = self._create_child_runtime(
            child_exec_id=child_exec_id,
            imported_envs=imported_envs,
            child_budget_hook=child_budget_hook,
        )
        self._occurrences.record_start(
            occurrence_key=occ_key, call_key=call_key, target_kind="program",
            target_key=target_label, started_epoch_ms=self.now_epoch_ms(),
            child_execution_id=child_exec_id,
        )

        async def _execute_tracked() -> JsonValue:
            return await self._run_tracked(
                occ_key=occ_key,
                call_key=call_key,
                coro=child_rt.execute_coordinator(coord_key, coord_cfg, adapted_in),
                child_execution_id=child_exec_id,
            )

        async def _execute_and_adapt() -> JsonValue:
            if child_budget_hook is not None:
                async with child_budget_hook.track_task():
                    out = await _execute_tracked()
            else:
                out = await _execute_tracked()
            return adapt_slot_output(self._catalog, adapter, out)

        def _mark_cancelled(reason: str) -> None:
            self._finish_occurrence(
                occ_key, call_key, StepOccurrenceStatus.CANCELLED,
                child_id=child_exec_id, error=reason or None,
            )

        task = asyncio.create_task(_execute_and_adapt())
        return LocalChildHandle(child_exec_id, task, on_cancel=_mark_cancelled)

    async def invoke(
        self,
        slot: Slot[Any] | CallBinding,
        input_data: BaseModel | Mapping[str, JsonValue],
        *,
        options: ProgramCallOptions | None = None,
    ) -> Any:
        """Invoke either an OperationBinding or a ProgramBinding behind one Slot[C] (K-07)."""
        binding, slot_contract = unwrap_slot(slot)
        timeout = options.timeout_seconds if options else None
        if isinstance(binding, ProgramBinding):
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
        occ_key, call_key = self._next_keys(options)
        return await self._invoke_operation(
            binding, to_json_dict(input_data), slot_contract=slot_contract, occ_key=occ_key,
            call_key=call_key, timeout_seconds=timeout,
            budget_cap_microusd=options.budget_cap_microusd if options else None,
            environment=options.environment if options else None,
        )

    async def emit_event(
        self,
        event: BaseModel | Mapping[str, JsonValue],
        *,
        delivery: StreamDelivery = StreamDelivery.DURABLE,
        event_type: str | None = None,
    ) -> None:
        resolved = event_type or (type(event).__name__ if isinstance(event, BaseModel) else "event")
        payload = to_json_dict(event)
        self._events.append(
            {"event_type": resolved, "delivery": delivery.value, "payload": payload}
        )
        self._occurrences.record_event(
            event_type=resolved, delivery=delivery, payload=payload,
            emitted_epoch_ms=self.now_epoch_ms(),
        )

    async def sleep(self, seconds: float) -> None:
        if self._budget_hook is not None:
            await self._budget_hook.bounded_sleep(seconds, asyncio.sleep)
            return
        if seconds > 0:
            await asyncio.sleep(seconds)

    async def store_blob(self, payload: bytes, *, media_type: str = "application/json") -> str:
        return await self._blob_store.put(payload, media_type=media_type)

    async def load_blob(self, ref: str) -> bytes:
        return await self._blob_store.get(ref)
