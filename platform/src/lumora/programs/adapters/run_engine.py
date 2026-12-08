"""Unified Run Engine ProgramRuntime adapter over CoordinationOperations (ADR-0001 K-05)."""

import asyncio
import inspect
from collections.abc import Callable, Collection, Mapping
from typing import Any

from pydantic import BaseModel, JsonValue, ValidationError
from runengine.coordination import RunRequest
from runengine.coordination.children import child_run_id
from runengine.coordination.ports import CoordinationOperations
from runengine.coordination.targets import EnvironmentTarget, ExecutionTarget
from runengine.invocation.config import ExecutorConfig

from lumora.catalog import Catalog
from lumora.operations import MediationGate
from lumora.programs import call_support as cs
from lumora.programs.adapters import run_engine_environments as re_envs
from lumora.programs.adapters.run_engine_support import (
    AdmittedRunLifecycle,
    PinnedChildRevision,
    PinnedOperationDelivery,
    TrackedChildHandle,
    execute_budgeted_re10,
)
from lumora.programs.blobs import BlobStore, InMemoryBlobStore, project_json_blob
from lumora.programs.errors import (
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
    NamedEnvironmentSpec,
    OperationBinding,
    ProgramBinding,
    ProgramCallOptions,
    ProgramSlot,
    RetryPolicy,
    Slot,
    StreamDelivery,
)

type OperationWorkerCallable = Callable[..., Any]


class RunEngineProgramRuntime:
    """Single deterministic ProgramRuntime backed by Run Engine CoordinationOperations."""

    def __init__(
        self, operations: CoordinationOperations, *, catalog: Catalog,
        operation_worker: OperationWorkerCallable,
        child_coordinator_entrypoint: Callable[..., Any],
        reconcile_worker: OperationWorkerCallable | None = None,
        blob_store: BlobStore | None = None, root_execution_id: str | None = None,
        pinned_revisions: Mapping[str, PinnedChildRevision] | None = None,
        pinned_operation_delivery: Mapping[str, PinnedOperationDelivery] | None = None,
        budget_hook: ExecutionBudgetHook | None = None, admission_id: str | None = None,
        placement: str = "trusted", owner_id: str = "system",
        default_target: ExecutorConfig | None = None,
        declared_environments: Mapping[str, NamedEnvironmentSpec] | None = None,
        allowed_profile_names: Collection[str] | None = None,
        sandboxed_profile_names: Collection[str] | None = None,
        admitted_lifecycle: AdmittedRunLifecycle | None = None,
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
        self._default_target = default_target
        self._declared_environments: dict[str, NamedEnvironmentSpec] = dict(
            declared_environments or {}
        )
        self._allowed_profile_names: tuple[str, ...] = tuple(
            sorted(allowed_profile_names or ())
        )
        self._sandboxed_profile_names: frozenset[str] = frozenset(sandboxed_profile_names or ())
        self._admitted_lifecycle = admitted_lifecycle
        self._binding_slots_by_id: dict[int, str] = {}
        self._binding_slots_by_sig: dict[str, list[str]] = {}
        self._inline_threshold_bytes = 32_768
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

    @property
    def deferred_blob_hydration(self) -> bool:
        return self._admitted_lifecycle is not None

    async def project_blob(
        self, *, ref: str, sha256: str, path: tuple[str, ...], threshold_bytes: int
    ) -> JsonValue:
        project_fn = getattr(self._blob_store, "project", None)
        if callable(project_fn):
            return await project_fn(
                ref=ref, sha256=sha256, path=path, threshold_bytes=threshold_bytes
            )
        return await project_json_blob(
            self._blob_store, ref=ref, sha256=sha256, path=path, threshold_bytes=threshold_bytes
        )

    async def record_child_finish(
        self, *, occurrence_key: str, call_key: str, status: StepOccurrenceStatus,
        child_execution_id: str, error_message: str | None = None,
    ) -> None:
        self._occurrences.record_finish(
            occurrence_key=occurrence_key, call_key=call_key, status=status,
            finished_epoch_ms=self.now_epoch_ms(), child_execution_id=child_execution_id,
            error_message=error_message,
        )
        await self._publish_occurrence_snapshot()
        if self._admitted_lifecycle is not None:
            await self._admitted_lifecycle.after_finish_child(
                self._ops, child_workflow_id=child_execution_id, call_key=call_key,
                occ_key=occurrence_key, status=status, error_message=error_message,
            )

    def translate_child_error(self, exc: BaseException) -> BaseException:
        return self._admitted_lifecycle.translate_error(exc) if self._admitted_lifecycle else exc

    def now_epoch_ms(self) -> int:
        return int(self._ops.now().timestamp() * 1000)

    def _next_keys(self, options: ProgramCallOptions | None) -> tuple[str, str]:
        self._call_seq += 1
        call_key = options.call_key if options and options.call_key else f"call#{self._call_seq}"
        occ_key = options.occurrence_key if options and options.occurrence_key else call_key
        return occ_key, call_key

    def _slot_path_for(self, binding: CallBinding) -> str | None:
        return re_envs.resolve_runtime_binding_slot(
            binding, by_id=self._binding_slots_by_id, by_sig=self._binding_slots_by_sig
        )

    async def _publish_occurrence_snapshot(self) -> None:
        items = self._occurrences.all_occurrences()
        await self._ops.publish_snapshot({
            "execution_id": self._ops.run_id,
            "items": [item.model_dump(mode="json") for item in items],
            "next_cursor": self._occurrences.latest_cursor or None,
            "total": len(items), "has_more": False,
        })

    def _delivery_meta(self, operation_key: str) -> PinnedOperationDelivery:
        pinned = self._pinned_delivery.get(operation_key)
        if pinned is not None:
            return pinned
        desc = self._catalog.operation(operation_key)
        return PinnedOperationDelivery(
            effects=desc.effects, supports_reconcile=desc.supports_reconcile
        )

    def _make_reconcile_fn(
        self, *, binding: OperationBinding, call_key: str, occ_key: str, slot_path: str | None,
        adapted_in: dict[str, JsonValue], worker_kwargs: dict[str, JsonValue],
        target: ExecutionTarget | None = None, env_name: str | None = None,
    ) -> Callable[[int], Any] | None:
        if self._admitted_lifecycle is not None:
            lifecycle = self._admitted_lifecycle
            return lambda attempt: lifecycle.reconcile_step(
                self._ops, binding=binding, call_key=call_key, occ_key=occ_key,
                slot_path=slot_path, attempt=attempt, input_data=adapted_in,
                env_name=env_name,
            )
        if self._reconcile_worker is None:
            return None
        return re_envs.make_direct_reconcile_fn(
            self._ops, self._reconcile_worker, call_key=call_key,
            worker_kwargs=worker_kwargs, target=target,
        )

    def _make_attempt_runner(
        self, *, binding: OperationBinding, call_key: str, occ_key: str, slot_path: str | None,
        adapted_in: dict[str, JsonValue], env_name: str | None,
        budget_cap: int | None, delivery: PinnedOperationDelivery,
    ) -> Callable[[int, float | None], Any] | None:
        if self._admitted_lifecycle is None:
            return None
        lifecycle = self._admitted_lifecycle
        threshold = self._inline_threshold_bytes
        return lambda attempt, eff_timeout: lifecycle.invoke_step(
            self._ops, binding=binding, call_key=call_key, occ_key=occ_key, slot_path=slot_path,
            attempt=attempt, input_data=adapted_in, env_name=env_name, timeout_seconds=eff_timeout,
            budget_cap_microusd=budget_cap, delivery=delivery, inline_threshold_bytes=threshold,
        )

    async def _invoke_child_program(
        self, slot: Slot[Any] | CallBinding, input_data: BaseModel | Mapping[str, JsonValue],
        *, options: ProgramCallOptions | None,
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
        self, slot: Slot[Any] | CallBinding, input_data: BaseModel | Mapping[str, JsonValue],
        *, options: ProgramCallOptions | None = None,
    ) -> Any:
        binding, slot_contract = cs.unwrap_slot(slot)
        if isinstance(binding, ProgramBinding):
            return await self._invoke_child_program(slot, input_data, options=options)
        timeout = options.timeout_seconds if options else None
        budget_cap = options.budget_cap_microusd if options else None
        occ_key, call_key = self._next_keys(options)
        slot_path = self._slot_path_for(binding)
        call_budget_hook = (
            await self._budget_hook.with_call_cap(
                scope_key=f"op:{call_key}", max_cost_microusd=budget_cap
            )
            if self._budget_hook is not None and budget_cap is not None
            else self._budget_hook
        )
        shape = self._catalog.evaluate_shape(binding.operation_key, binding.config)
        adapter = cs.resolve_slot_adapter(
            self._catalog, target_contract=shape.contract_key, slot_contract=slot_contract
        )
        adapted_in = cs.adapt_slot_input(self._catalog, adapter, cs.to_json_dict(input_data))
        delivery = self._delivery_meta(binding.operation_key)
        op_desc = self._catalog.operation(binding.operation_key)
        exec_target = re_envs.resolve_execution_target(
            binding=binding, options=options, declared_environments=self._declared_environments,
            default_target=self._default_target,
            requires_sandbox=MediationGate().requires_sandbox(op_desc),
            allowed_profile_names=self._allowed_profile_names,
            sandboxed_profile_names=self._sandboxed_profile_names,
            admitted_mode=self._admitted_lifecycle is not None,
        )
        env_name = exec_target.name if isinstance(exec_target, EnvironmentTarget) else None
        self._occurrences.record_start(
            occurrence_key=occ_key, call_key=call_key, target_kind="operation",
            target_key=binding.operation_key, started_epoch_ms=self.now_epoch_ms(),
        )
        await self._publish_occurrence_snapshot()
        worker_kwargs: dict[str, JsonValue] = {
            "operation_key": binding.operation_key, "config": dict(binding.config),
            "input_data": adapted_in, "owner_id": self._owner_id,
            "placement_profile": binding.placement_profile,
            "approval_policy": binding.approval_policy.value,
            "call_key": call_key, "occurrence_key": occ_key,
            "execution_id": self._ops.run_id, "root_execution_id": self._root_execution_id,
        }
        reconcile_fn = (
            self._make_reconcile_fn(
                binding=binding, call_key=call_key, occ_key=occ_key, slot_path=slot_path,
                adapted_in=adapted_in, worker_kwargs=worker_kwargs, target=exec_target,
                env_name=env_name,
            )
            if delivery.supports_reconcile
            else None
        )
        attempt_runner = self._make_attempt_runner(
            binding=binding, call_key=call_key, occ_key=occ_key, slot_path=slot_path,
            adapted_in=adapted_in, env_name=env_name, budget_cap=budget_cap, delivery=delivery,
        )
        lifecycle = self._admitted_lifecycle
        close_lineage = (
            (lambda: lifecycle.close_step_lineage(
                self._ops, call_key=call_key, occ_key=occ_key, slot_path=slot_path
            ))
            if lifecycle is not None
            else None
        )
        try:
            result = await execute_budgeted_re10(
                self._ops, self._operation_worker, call_key=call_key, delivery=delivery,
                retry_policy=binding.retry_policy, reconcile_fn=reconcile_fn,
                worker_kwargs=worker_kwargs, requested_timeout=timeout,
                budget_hook=call_budget_hook, target=exec_target, attempt_runner=attempt_runner,
                on_lineage_terminal=close_lineage,
            )
        except Exception as exc:
            err_msg = format_validation_error(exc) if isinstance(exc, ValidationError) else str(exc)
            self._occurrences.record_finish(
                occurrence_key=occ_key, call_key=call_key, status=StepOccurrenceStatus.FAILED,
                finished_epoch_ms=self.now_epoch_ms(), error_message=err_msg[:512],
            )
            await self._publish_occurrence_snapshot()
            raise
        self._occurrences.record_finish(
            occurrence_key=occ_key, call_key=call_key, status=StepOccurrenceStatus.COMPLETED,
            finished_epoch_ms=self.now_epoch_ms(),
        )
        await self._publish_occurrence_snapshot()
        return cs.adapt_slot_output(self._catalog, adapter, result)

    async def start_child(
        self, slot: ProgramSlot[Any] | ProgramBinding,
        input_data: BaseModel | Mapping[str, JsonValue],
        *, options: ProgramCallOptions | None = None,
    ) -> ChildExecutionHandle[Any]:
        """Start a durable Run Engine child coordination with ZERO auto-retry (K-07)."""
        binding, slot_contract = cs.unwrap_slot(slot)
        if not isinstance(binding, ProgramBinding):
            raise ProgramValidationError("start_child requires ProgramSlot or ProgramBinding")
        if self._budget_hook is not None:
            self._budget_hook.check_deadline()
        coord_key, coord_cfg, target_label, is_inline = re_envs.resolve_pinned_child_binding(
            binding, pinned_revisions=self._pinned_revisions, owner_id=self._owner_id
        )
        coord_desc = self._catalog.coordinator(coord_key)
        adapter = cs.resolve_slot_adapter(
            self._catalog, target_contract=coord_desc.implements, slot_contract=slot_contract
        )
        adapted_in = cs.adapt_slot_input(self._catalog, adapter, cs.to_json_dict(input_data))
        occ_key, call_key = self._next_keys(options)
        slot_path = self._slot_path_for(binding)
        budget_cap = options.budget_cap_microusd if options else None
        effective_hook = self._budget_hook
        if effective_hook is not None and budget_cap is not None:
            effective_hook = await effective_hook.with_call_cap(
                scope_key=f"child:{call_key}", max_cost_microusd=budget_cap
            )
        child_owned_envs, env_imports = re_envs.build_child_run_environments(
            child_config=coord_cfg, environment_imports=binding.environment_imports,
            parent_environments=self._declared_environments,
            allowed_profile_names=self._allowed_profile_names,
        )
        child_input = re_envs.build_child_run_input(
            coordinator_key=coord_key, config=coord_cfg, input_data=adapted_in,
            root_execution_id=self._root_execution_id, parent_execution_id=self._ops.run_id,
            admission_id=self._admission_id, placement=self._placement,
            budget_chain=getattr(effective_hook, "chain", None), owner_id=self._owner_id,
            pinned_revisions=self._pinned_revisions, pinned_delivery=self._pinned_delivery,
            allowed_profile_names=self._allowed_profile_names,
            sandboxed_profile_names=tuple(sorted(self._sandboxed_profile_names)),
        )
        child_wf_id = child_run_id(self._ops.run_id, call_key)
        if self._admitted_lifecycle is not None:
            extra = await self._admitted_lifecycle.before_start_child(
                self._ops, child_workflow_id=child_wf_id, call_key=call_key, occ_key=occ_key,
                slot_path=slot_path, is_inline=is_inline, target_label=target_label,
                budget_cap_microusd=budget_cap, environment_imports=env_imports,
            )
            child_input = {**child_input, **extra}
        handle = await re_envs.start_child_compensated(
            self._ops,
            lambda: RunRequest.create(
                self._child_entrypoint, input=child_input, environments=child_owned_envs or None
            ),
            child_wf_id=child_wf_id, call_key=call_key, occ_key=occ_key,
            env_imports=env_imports, admitted_lifecycle=self._admitted_lifecycle,
        )
        self._occurrences.record_start(
            occurrence_key=occ_key, call_key=call_key, target_kind="program",
            target_key=target_label, started_epoch_ms=self.now_epoch_ms(),
            child_execution_id=handle.run_id,
        )
        await self._publish_occurrence_snapshot()
        return TrackedChildHandle(
            handle, runtime=self, occ_key=occ_key, call_key=call_key, adapter=adapter
        )

    async def emit_event(
        self, event: BaseModel | Mapping[str, JsonValue], *,
        delivery: StreamDelivery = StreamDelivery.DURABLE, event_type: str | None = None,
    ) -> None:
        name = event_type or (type(event).__name__ if isinstance(event, BaseModel) else "event")
        await self._ops.publish_event(
            name, {"delivery": delivery.value, "payload": cs.to_json_dict(event)}
        )

    async def sleep(self, seconds: float) -> None:
        if self._budget_hook is not None:
            await self._budget_hook.bounded_sleep(seconds, self._ops.sleep)
        elif seconds > 0:
            await self._ops.sleep(seconds)

    async def store_blob(self, payload: bytes, *, media_type: str = "application/json") -> str:
        return await self._blob_store.put(payload, media_type=media_type)

    async def load_blob(self, ref: str) -> bytes:
        return await self._blob_store.get(ref)

    async def execute_coordinator(
        self, coordinator_key: str, config: Mapping[str, JsonValue],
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
        self._binding_slots_by_id, self._binding_slots_by_sig = (
            re_envs.index_runtime_binding_slots(cfg)
        )
        threshold = getattr(cfg, "inline_value_threshold_bytes", None)
        if isinstance(threshold, int) and threshold > 0:
            self._inline_threshold_bytes = threshold
        if not self._declared_environments:
            self._declared_environments = re_envs.parse_declared_environments(config)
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
    "AdmittedRunLifecycle", "PinnedChildRevision", "PinnedOperationDelivery",
    "RunEngineProgramRuntime", "Effects", "RetryPolicy",
]
