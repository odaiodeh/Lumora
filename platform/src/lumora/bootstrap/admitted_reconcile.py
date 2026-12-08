"""Named-environment reconciliation workflow helper for admitted Run Engine runs (DP9, K-05)."""

import asyncio
from collections.abc import Mapping
from contextlib import suppress
from typing import Any

from pydantic import JsonValue
from runengine.coordination.ports import CoordinationOperations
from runengine.coordination.targets import EnvironmentTarget
from runengine.invocation.errors import (
    InvocationApplicationError,
    InvocationContractError,
    InvocationInfrastructureError,
)
from runengine.invocation.models import InvocationRequest

from lumora.bootstrap.receiver import reconcile_zero_vault_from_run_engine
from lumora.bootstrap.worker_activities import (
    finalize_named_env_reconcile_activity,
    finalize_named_env_step_activity,
    prepare_named_env_reconcile_activity,
)
from lumora.bootstrap.worker_support_activities import recover_admitted_step_activity
from lumora.bootstrap.workflow_adapters import (
    await_shielded_cleanup,
    failure_from_engine_error,
    run_workflow_activity,
)
from lumora.operations.adapters.run_engine import map_engine_failure
from lumora.sdk import (
    DispatchPhase,
    ExecutionFailure,
    OperationBinding,
    ReconcileOutcome,
    ReconcileResult,
)


async def finalize_named_env_step(
    ops: CoordinationOperations, *, admission_id: str, namespace: str, execution_id: str,
    call_key: str, attempt: int, lease_id: str, resolved_slot: str, succeeded: bool,
    cancelled: bool, failure: ExecutionFailure | None, raw_out: Any, owns_ledger: bool,
    inline_threshold_bytes: int,
) -> dict[str, Any]:
    """Finalize a named-environment step lease, budget settlement & scrubbed Claim-Check spill."""
    phase = (
        DispatchPhase.DISPATCHED
        if succeeded
        else (failure.dispatch_phase if failure is not None else DispatchPhase.UNKNOWN)
    )
    fin_coro = run_workflow_activity(
        ops, finalize_named_env_step_activity, f"{ops.run_id}:{call_key}:a{attempt}:fin",
        {
            "admission_id": admission_id, "namespace": namespace, "workflow_id": ops.run_id,
            "execution_id": execution_id, "call_key": call_key, "attempt": attempt,
            "lease_id": lease_id, "slot_path": resolved_slot, "succeeded": succeeded,
            "cancelled": cancelled, "dispatch_phase": phase.value,
            "raw_value": raw_out if succeeded else None,
            "error_message": failure.message if failure is not None else None,
            "owns_ledger_key": owns_ledger, "inline_threshold_bytes": inline_threshold_bytes,
        },
        "Named-env step finalization failed",
    )
    if cancelled:
        await await_shielded_cleanup(fin_coro)
        return {}
    return dict(await fin_coro)


async def recover_outer_dispatch_failure(
    ops: CoordinationOperations, *, admission_id: str, execution_id: str, call_key: str,
    attempt: int, qualified_slot: str | None, failure: ExecutionFailure, cancelled: bool,
) -> None:
    """Idempotently revoke active attempt & settle RESERVED budget after outer activity loss."""
    coro = run_workflow_activity(
        ops, recover_admitted_step_activity, f"{ops.run_id}:{call_key}:a{attempt}:recover",
        {
            "admission_id": admission_id, "execution_id": execution_id,
            "call_key": call_key, "attempt": attempt, "slot_path": qualified_slot,
            "dispatch_phase": failure.dispatch_phase.value, "cancelled": cancelled,
            "error_message": failure.message,
        },
        "Step recovery failed",
    )
    if cancelled:
        await await_shielded_cleanup(coro)
        return
    with suppress(BaseException):
        await coro


async def _finalize_named_env_reconcile(
    ops: CoordinationOperations, *, admission_id: str, namespace: str, execution_id: str,
    call_key: str, attempt: int, lease_id: str, succeeded: bool, cancelled: bool,
    raw_out: Any, err_msg: str | None,
) -> dict[str, Any]:
    fin_coro = run_workflow_activity(
        ops, finalize_named_env_reconcile_activity,
        f"{ops.run_id}:{call_key}:reconcile:{attempt}:fin",
        {
            "admission_id": admission_id, "namespace": namespace, "workflow_id": ops.run_id,
            "execution_id": execution_id, "call_key": call_key, "attempt": attempt,
            "lease_id": lease_id, "succeeded": succeeded,
            "raw_value": raw_out if succeeded else None, "error_message": err_msg,
        },
        "Named-env reconcile finalization failed",
    )
    if cancelled:
        await await_shielded_cleanup(fin_coro)
        return {}
    res_val = await fin_coro
    return dict(res_val) if isinstance(res_val, Mapping) else {}


async def run_named_env_reconcile(
    ops: CoordinationOperations, *, env_lock: asyncio.Lock, admission_id: str, execution_id: str,
    owner_id: str, namespace: str, gateway_url: str | None, budget_scope_ids: list[str],
    binding: OperationBinding, call_key: str, occ_key: str, qualified_slot: str | None,
    attempt: int, input_data: dict[str, JsonValue], env_name: str, owner_wf: str, owner_env: str,
) -> ReconcileResult:
    """Execute @op.reconcile inside the original retained EnvironmentTarget with RE-09b lease."""
    async with env_lock:
        lease = await run_workflow_activity(
            ops, prepare_named_env_reconcile_activity,
            f"{ops.run_id}:{call_key}:reconcile:{attempt}:prep",
            {
                "admission_id": admission_id, "namespace": namespace, "workflow_id": ops.run_id,
                "execution_id": execution_id, "call_key": call_key, "attempt": attempt,
                "slot_path": qualified_slot, "operation_key": binding.operation_key,
                "parent_budget_scope_ids": list(budget_scope_ids),
                "env_owner_workflow_id": owner_wf, "env_owner_name": owner_env,
                "gateway_url": gateway_url,
            },
            "Named-env reconcile prep failed",
        )
        lease_id = str(lease.get("lease_id") or f"{call_key}:reconcile:{attempt}#a{attempt}")
        rec_req = InvocationRequest.create(
            reconcile_zero_vault_from_run_engine,
            invocation_id=f"{ops.run_id}:{call_key}:reconcile:{attempt}",
            kwargs={
                "operation_key": str(lease.get("operation_key") or binding.operation_key),
                "config": dict(lease.get("config") or binding.config),
                "input_data": dict(input_data),
                "owner_id": str(lease.get("owner_id") or owner_id),
                "occurrence_key": occ_key,
            },
            max_attempts=1,
        )
        succeeded, cancelled, raw_out, err_msg = False, False, None, None
        fin_res: dict[str, Any] = {}
        try:
            outcome = await ops.execute(rec_req, target=EnvironmentTarget(name=env_name))
            if outcome.success:
                succeeded, raw_out = True, outcome.value
            else:
                assert outcome.failure is not None
                err_msg = map_engine_failure(outcome.failure).message
        except asyncio.CancelledError:
            cancelled, err_msg = True, "Named-environment reconcile cancelled"
            raise
        except (
            InvocationApplicationError, InvocationContractError, InvocationInfrastructureError
        ) as exc:
            err_msg = failure_from_engine_error(exc).message
        finally:
            fin_res = await _finalize_named_env_reconcile(
                ops, admission_id=admission_id, namespace=namespace, execution_id=execution_id,
                call_key=call_key, attempt=attempt, lease_id=lease_id, succeeded=succeeded,
                cancelled=cancelled, raw_out=raw_out, err_msg=err_msg,
            )
        if fin_res:
            return ReconcileResult.model_validate(fin_res)
        return ReconcileResult(
            outcome=ReconcileOutcome.STILL_UNKNOWN,
            message=err_msg or "Invalid named-env reconcile result",
        )
