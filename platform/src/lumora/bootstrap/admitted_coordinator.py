"""Unified RunEngineProgramRuntime entrypoint for admitted Local & Temporal runs (K-05)."""

import asyncio
from collections.abc import Mapping
from typing import Any

from pydantic import JsonValue
from runengine.coordination.ports import CoordinationOperations
from runengine.coordination.targets import EnvironmentTarget
from runengine.invocation.errors import (
    InvocationApplicationError,
    InvocationContractError,
    InvocationInfrastructureError,
)
from runengine.invocation.models import InvocationOutcome, InvocationRequest

from lumora.bootstrap import worker_activities as w_act
from lumora.bootstrap import worker_support_activities as w_sup
from lumora.bootstrap import workflow_adapters as wf
from lumora.bootstrap.admitted_reconcile import (
    finalize_named_env_step,
    recover_outer_dispatch_failure,
    run_named_env_reconcile,
)
from lumora.bootstrap.catalog import build_v4_catalog
from lumora.bootstrap.receiver import invoke_zero_vault_from_run_engine
from lumora.executions.domain.budgets import WorkLimit, WorkLimitExceeded
from lumora.operations.adapters.run_engine import (
    build_re10_invocation_request,
    map_engine_failure,
)
from lumora.programs.adapters.run_engine import (
    PinnedOperationDelivery,
    RunEngineProgramRuntime,
)
from lumora.programs.occurrences import StepOccurrenceStatus
from lumora.sdk import (
    DispatchPhase,
    ExecutionFailure,
    FailureKind,
    OperationBinding,
    ReconcileOutcome,
    ReconcileResult,
)


class _AdmittedRunLifecycle:
    """Zero-Vault RE-09b admitted lifecycle adapter plugged into RunEngineProgramRuntime."""

    def __init__(
        self, ops: CoordinationOperations, payload: Mapping[str, Any],
        *, deadline_hook: wf.WorkflowDeadlineBudgetHook,
    ) -> None:
        self._payload = payload
        self._deadline_hook = deadline_hook
        self._admission_id = str(payload.get("admission_id") or payload["execution_id"])
        self._execution_id = ops.run_id
        self._root_execution_id = str(payload["root_execution_id"])
        self._owner_id = str(payload["owner_id"])
        self._namespace = str(payload["namespace"])
        self._gateway_url = payload.get("gateway_url")
        self._deadline_epoch_ms = payload.get("deadline_epoch_ms")
        self._slot_prefix = str(payload.get("slot_prefix") or "")
        self._budget_scope_ids = [str(s) for s in (payload.get("budget_scope_ids") or ())]
        self._env_owners = wf.build_env_owner_map(ops, payload)
        self._env_locks: dict[str, asyncio.Lock] = {}
        self._depth = int(payload.get("depth") or 0)

    def _qualify(self, slot_path: str | None) -> str | None:
        return wf.qualify_slot_path(self._slot_prefix, slot_path)

    async def _finalize_named_env(
        self, ops: CoordinationOperations, *, call_key: str, attempt: int, lease_id: str,
        resolved_slot: str, succeeded: bool, cancelled: bool, failure: ExecutionFailure | None,
        raw_out: Any, owns_ledger: bool, inline_threshold_bytes: int,
    ) -> dict[str, Any]:
        return await finalize_named_env_step(
            ops, admission_id=self._admission_id, namespace=self._namespace,
            execution_id=self._execution_id, call_key=call_key, attempt=attempt,
            lease_id=lease_id, resolved_slot=resolved_slot, succeeded=succeeded,
            cancelled=cancelled, failure=failure, raw_out=raw_out, owns_ledger=owns_ledger,
            inline_threshold_bytes=inline_threshold_bytes,
        )

    async def _prepare_named_env(
        self, ops: CoordinationOperations, *, binding: OperationBinding, call_key: str,
        qualified_slot: str | None, attempt: int, budget_cap_microusd: int | None,
        owner_wf: str, owner_env: str,
    ) -> dict[str, Any]:
        try:
            lease = await wf.run_workflow_activity(
                ops, w_act.prepare_named_env_step_activity,
                f"{ops.run_id}:{call_key}:a{attempt}:prep",
                {
                    "admission_id": self._admission_id,
                    "root_execution_id": self._root_execution_id,
                    "namespace": self._namespace, "workflow_id": ops.run_id,
                    "execution_id": self._execution_id, "call_key": call_key, "attempt": attempt,
                    "slot_path": qualified_slot, "operation_key": binding.operation_key,
                    "parent_budget_scope_ids": list(self._budget_scope_ids),
                    "budget_cap_microusd": budget_cap_microusd,
                    "env_owner_workflow_id": owner_wf, "env_owner_name": owner_env,
                    "gateway_url": self._gateway_url,
                },
                "Named-env step prep failed",
            )
        except asyncio.CancelledError:
            await self._recover_outer_dispatch_failure(
                ops, call_key=call_key, attempt=attempt, qualified_slot=qualified_slot,
                failure=ExecutionFailure(
                    kind=FailureKind.CANCELLED, message="Named-environment step cancelled",
                    dispatch_phase=DispatchPhase.UNKNOWN, retryable=False,
                ),
                cancelled=True,
            )
            raise
        if not lease.get("ok", True) and isinstance(lease.get("budget_exceeded"), Mapping):
            raise wf.decode_budget_exceeded(lease["budget_exceeded"])
        return dict(lease)

    async def _invoke_named_env(
        self, ops: CoordinationOperations, *, binding: OperationBinding, call_key: str,
        occ_key: str, qualified_slot: str | None, attempt: int,
        input_data: dict[str, JsonValue], env_name: str, timeout_seconds: float | None,
        budget_cap_microusd: int | None, delivery: PinnedOperationDelivery,
        inline_threshold_bytes: int,
    ) -> InvocationOutcome | ExecutionFailure:
        owner_wf, owner_env = self._env_owners.get(env_name, (ops.run_id, env_name))
        async with self._env_locks.setdefault(env_name, asyncio.Lock()):
            lease = await self._prepare_named_env(
                ops, binding=binding, call_key=call_key, qualified_slot=qualified_slot,
                attempt=attempt, budget_cap_microusd=budget_cap_microusd,
                owner_wf=owner_wf, owner_env=owner_env,
            )
            resolved_slot = str(lease.get("slot_path") or qualified_slot or call_key)
            owns_ledger = bool(lease.get("owns_ledger_key", False))
            lease_id = str(lease.get("lease_id") or f"{call_key}#a{attempt}")
            step_req = build_re10_invocation_request(
                invoke_zero_vault_from_run_engine,
                invocation_id=f"{ops.run_id}:{call_key}:a{attempt}",
                attempt=attempt, effects=delivery.effects, retry_policy=binding.retry_policy,
                kwargs={
                    "operation_key": str(lease.get("operation_key") or binding.operation_key),
                    "config": dict(lease.get("config") or binding.config),
                    "input_data": dict(input_data),
                    "owner_id": str(lease.get("owner_id") or self._owner_id),
                    "occurrence_key": occ_key,
                    "inline_threshold_bytes": inline_threshold_bytes,
                },
                start_to_close_timeout=timeout_seconds, manage_retries_in_lumora=True,
            )
            succeeded, cancelled, raw_out = False, False, None
            failure: ExecutionFailure | None = None
            fin_res: dict[str, Any] = {}
            try:
                outcome = await ops.execute(step_req, target=EnvironmentTarget(name=env_name))
                if outcome.success:
                    succeeded, raw_out = True, outcome.value
                else:
                    assert outcome.failure is not None
                    failure = map_engine_failure(outcome.failure)
            except asyncio.CancelledError:
                cancelled = True
                failure = ExecutionFailure(
                    kind=FailureKind.CANCELLED, message="Named-environment step cancelled",
                    dispatch_phase=DispatchPhase.UNKNOWN, retryable=False,
                )
                raise
            except (
                InvocationApplicationError, InvocationContractError, InvocationInfrastructureError
            ) as exc:
                failure = wf.failure_from_engine_error(exc)
            finally:
                fin_res = await self._finalize_named_env(
                    ops, call_key=call_key, attempt=attempt, lease_id=lease_id,
                    resolved_slot=resolved_slot, succeeded=succeeded, cancelled=cancelled,
                    failure=failure, raw_out=raw_out, owns_ledger=owns_ledger,
                    inline_threshold_bytes=inline_threshold_bytes,
                )
            if succeeded:
                return InvocationOutcome.from_value(fin_res.get("output"))
            assert failure is not None
            return failure.model_copy(
                update={"message": str(fin_res.get("error_message") or failure.message)}
            )

    async def _recover_outer_dispatch_failure(
        self, ops: CoordinationOperations, *, call_key: str, attempt: int,
        qualified_slot: str | None, failure: ExecutionFailure, cancelled: bool,
    ) -> None:
        await recover_outer_dispatch_failure(
            ops, admission_id=self._admission_id, execution_id=self._execution_id,
            call_key=call_key, attempt=attempt, qualified_slot=qualified_slot,
            failure=failure, cancelled=cancelled,
        )

    async def _invoke_ordinary_step(
        self, ops: CoordinationOperations, *, binding: OperationBinding, call_key: str,
        qualified_slot: str | None, attempt: int, input_data: dict[str, JsonValue],
        timeout_seconds: float | None, budget_cap_microusd: int | None,
        inline_threshold_bytes: int,
    ) -> InvocationOutcome | ExecutionFailure:
        outer_timeout = timeout_seconds + 15.0 if timeout_seconds is not None else None
        req = InvocationRequest.create(
            w_act.dispatch_admitted_step_activity,
            invocation_id=f"{ops.run_id}:{call_key}:a{attempt}",
            kwargs={
                "admission_id": self._admission_id,
                "root_execution_id": self._root_execution_id,
                "execution_id": self._execution_id, "call_key": call_key, "attempt": attempt,
                "slot_path": qualified_slot, "operation_key": binding.operation_key,
                "input_data": input_data, "parent_budget_scope_ids": list(self._budget_scope_ids),
                "budget_cap_microusd": budget_cap_microusd, "timeout_seconds": timeout_seconds,
                "gateway_url": self._gateway_url,
                "inline_threshold_bytes": inline_threshold_bytes,
            },
            max_attempts=1,
            start_to_close_timeout=outer_timeout,
        )
        try:
            outcome = await ops.execute(req)
        except asyncio.CancelledError:
            failure = ExecutionFailure(
                kind=FailureKind.CANCELLED, message="Dispatched step cancelled",
                dispatch_phase=DispatchPhase.UNKNOWN, retryable=False,
            )
            await self._recover_outer_dispatch_failure(
                ops, call_key=call_key, attempt=attempt, qualified_slot=qualified_slot,
                failure=failure, cancelled=True,
            )
            raise
        except (
            InvocationApplicationError, InvocationContractError, InvocationInfrastructureError
        ) as exc:
            failure = wf.failure_from_engine_error(exc)
            await self._recover_outer_dispatch_failure(
                ops, call_key=call_key, attempt=attempt, qualified_slot=qualified_slot,
                failure=failure, cancelled=False,
            )
            return failure
        if not outcome.success:
            assert outcome.failure is not None
            failure = map_engine_failure(outcome.failure)
            await self._recover_outer_dispatch_failure(
                ops, call_key=call_key, attempt=attempt, qualified_slot=qualified_slot,
                failure=failure, cancelled=False,
            )
            return failure
        res = outcome.value if isinstance(outcome.value, Mapping) else {}
        if isinstance(res.get("budget_exceeded"), Mapping):
            raise wf.decode_budget_exceeded(res["budget_exceeded"])
        if res.get("succeeded"):
            return InvocationOutcome.from_value(res.get("output"))
        return ExecutionFailure(
            kind=FailureKind(str(res.get("failure_kind") or FailureKind.EXECUTION_ERROR.value)),
            message=str(res.get("error_message") or f"Operation {binding.operation_key!r} failed"),
            dispatch_phase=DispatchPhase(
                str(res.get("dispatch_phase") or DispatchPhase.UNKNOWN.value)
            ),
            retryable=bool(res.get("retryable", False)),
        )

    async def invoke_step(
        self, ops: CoordinationOperations, *, binding: OperationBinding, call_key: str,
        occ_key: str, slot_path: str | None, attempt: int, input_data: dict[str, JsonValue],
        env_name: str | None, timeout_seconds: float | None, budget_cap_microusd: int | None,
        delivery: PinnedOperationDelivery, inline_threshold_bytes: int,
    ) -> InvocationOutcome | ExecutionFailure:
        qualified_slot = self._qualify(slot_path)
        if binding.approval_policy.requires_approval(delivery.effects):
            denied = await wf.await_attempt_approval_loop(
                ops, deadline_hook=self._deadline_hook, admission_id=self._admission_id,
                execution_id=self._execution_id, call_key=call_key, attempt=attempt,
                qualified_slot=qualified_slot, operation_key=binding.operation_key,
            )
            if denied is not None:
                return denied
        if env_name is not None:
            return await self._invoke_named_env(
                ops, binding=binding, call_key=call_key, occ_key=occ_key,
                qualified_slot=qualified_slot, attempt=attempt, input_data=input_data,
                env_name=env_name, timeout_seconds=timeout_seconds,
                budget_cap_microusd=budget_cap_microusd, delivery=delivery,
                inline_threshold_bytes=inline_threshold_bytes,
            )
        return await self._invoke_ordinary_step(
            ops, binding=binding, call_key=call_key, qualified_slot=qualified_slot,
            attempt=attempt, input_data=input_data, timeout_seconds=timeout_seconds,
            budget_cap_microusd=budget_cap_microusd, inline_threshold_bytes=inline_threshold_bytes,
        )

    async def reconcile_step(
        self, ops: CoordinationOperations, *, binding: OperationBinding, call_key: str,
        occ_key: str, slot_path: str | None, attempt: int, input_data: dict[str, JsonValue],
        env_name: str | None = None,
    ) -> ReconcileResult:
        qualified_slot = self._qualify(slot_path)
        if env_name is not None:
            owner_wf, owner_env = self._env_owners.get(env_name, (ops.run_id, env_name))
            return await run_named_env_reconcile(
                ops, env_lock=self._env_locks.setdefault(env_name, asyncio.Lock()),
                admission_id=self._admission_id, execution_id=self._execution_id,
                owner_id=self._owner_id, namespace=self._namespace, gateway_url=self._gateway_url,
                budget_scope_ids=self._budget_scope_ids, binding=binding, call_key=call_key,
                occ_key=occ_key, qualified_slot=qualified_slot, attempt=attempt,
                input_data=input_data, env_name=env_name, owner_wf=owner_wf, owner_env=owner_env,
            )
        res = await wf.run_workflow_activity(
            ops, w_act.reconcile_admitted_step_activity,
            f"{ops.run_id}:{call_key}:reconcile:{attempt}",
            {
                "admission_id": self._admission_id, "execution_id": self._execution_id,
                "call_key": call_key, "attempt": attempt, "slot_path": qualified_slot,
                "operation_key": binding.operation_key, "input_data": input_data,
                "parent_budget_scope_ids": list(self._budget_scope_ids),
                "gateway_url": self._gateway_url,
            },
            "Step reconcile failed",
        )
        if isinstance(res, Mapping):
            return ReconcileResult.model_validate(res)
        return ReconcileResult(outcome=ReconcileOutcome.STILL_UNKNOWN, message="Invalid reconcile")

    async def close_step_lineage(
        self, ops: CoordinationOperations, *, call_key: str, occ_key: str, slot_path: str | None
    ) -> None:
        del occ_key, slot_path
        await wf.run_workflow_activity(
            ops, w_sup.close_step_lineage_activity, f"{ops.run_id}:{call_key}:close-lineage",
            {"execution_id": self._execution_id, "call_key": call_key},
            "Step lineage close failed",
        )

    async def before_start_child(
        self, ops: CoordinationOperations, *, child_workflow_id: str, call_key: str,
        occ_key: str, slot_path: str | None, is_inline: bool, target_label: str,
        budget_cap_microusd: int | None, environment_imports: Mapping[str, str],
    ) -> dict[str, JsonValue]:
        qualified_child = self._qualify(slot_path) or ""
        child_prefix = (
            f"{qualified_child}.inline" if is_inline and qualified_child else qualified_child
        )
        reg_res = await wf.run_workflow_activity(
            ops, w_sup.register_child_coordinator_activity, f"{child_workflow_id}:coord-prep",
            {
                "admission_id": self._admission_id, "root_execution_id": self._root_execution_id,
                "namespace": self._namespace, "workflow_id": child_workflow_id,
                "parent_execution_id": self._execution_id, "call_key": call_key,
                "occ_key": occ_key, "target_label": target_label,
                "slot_path": qualified_child or None,
                "parent_budget_scope_ids": list(self._budget_scope_ids),
                "budget_cap_microusd": budget_cap_microusd,
                "deadline_epoch_ms": self._deadline_epoch_ms, "gateway_url": self._gateway_url,
                "relative_depth": self._depth + 1,
            },
            "Child coordinator registration failed",
        )
        if not reg_res.get("ok", True):
            if isinstance(reg_res.get("budget_exceeded"), Mapping):
                raise wf.decode_budget_exceeded(reg_res["budget_exceeded"])
            if isinstance(reg_res.get("work_limit_exceeded"), str):
                raise WorkLimitExceeded(WorkLimit(reg_res["work_limit_exceeded"]))
        child_env_owners: dict[str, list[str]] = {}
        for child_env, parent_env in sorted(environment_imports.items()):
            owner_wf, owner_env = self._env_owners.get(parent_env, (ops.run_id, parent_env))
            child_env_owners[child_env] = [owner_wf, owner_env]
        return {
            "admission_id": self._admission_id, "execution_id": child_workflow_id,
            "principal_id": self._payload.get("principal_id"), "slot_prefix": child_prefix,
            "gateway_url": self._gateway_url, "namespace": self._namespace,
            "budget_scope_ids": list(reg_res.get("budget_scope_ids") or self._budget_scope_ids),
            "deadline_epoch_ms": self._deadline_epoch_ms, "env_owners": child_env_owners,
            "depth": self._depth + 1,
        }

    async def after_finish_child(
        self, ops: CoordinationOperations, *, child_workflow_id: str, call_key: str,
        occ_key: str, status: StepOccurrenceStatus, error_message: str | None,
    ) -> None:
        succeeded = status is StepOccurrenceStatus.COMPLETED
        await wf.run_workflow_activity(
            ops, w_sup.complete_child_coordinator_activity, f"{child_workflow_id}:coord-fin",
            {
                "admission_id": self._admission_id, "namespace": self._namespace,
                "workflow_id": child_workflow_id, "parent_execution_id": self._execution_id,
                "call_key": call_key, "occ_key": occ_key, "status": status.value,
                "succeeded": succeeded,
                "reason": error_message or ("child_completed" if succeeded else "child_failed"),
            },
            "Child coordinator cleanup failed",
        )

    def translate_error(self, exc: BaseException) -> BaseException:
        return wf.translate_engine_budget_error(exc)


async def run_admitted_program_coordinator(
    ops: CoordinationOperations, payload: dict[str, Any]
) -> JsonValue:
    """Importable Run Engine coordinator entrypoint executing on unified RunEngineProgramRuntime."""
    catalog = build_v4_catalog()
    pinned_revs, pinned_delivery = wf.parse_pinned_closure(payload)
    deadline_hook = wf.WorkflowDeadlineBudgetHook(
        ops, deadline_epoch_ms=payload.get("deadline_epoch_ms"),
        scope_ids=tuple(str(s) for s in (payload.get("budget_scope_ids") or ())),
    )
    admission_id = str(payload.get("admission_id") or payload["execution_id"])
    runtime = RunEngineProgramRuntime(
        ops, catalog=catalog, operation_worker=invoke_zero_vault_from_run_engine,
        child_coordinator_entrypoint=run_admitted_program_coordinator,
        blob_store=wf.ActivityBlobStore(ops, admission_id=admission_id),
        root_execution_id=str(payload["root_execution_id"]),
        pinned_revisions=pinned_revs, pinned_operation_delivery=pinned_delivery,
        budget_hook=deadline_hook, admission_id=admission_id,
        placement=str(payload.get("placement") or "trusted"),
        owner_id=str(payload["owner_id"]),
        allowed_profile_names=tuple(payload.get("allowed_profile_names") or ()),
        sandboxed_profile_names=tuple(payload.get("sandboxed_profile_names") or ()),
        admitted_lifecycle=_AdmittedRunLifecycle(ops, payload, deadline_hook=deadline_hook),
    )
    return await runtime.execute_coordinator(
        str(payload["coordinator_key"]),
        dict(payload["config"]),
        dict(payload["input_data"]),
    )
