"""Run Engine worker activities for admitted step dispatch, named-env leases & reconcile."""

from typing import Any

from pydantic import JsonValue
from runengine.core.enums import DispatchPhase as EngineDispatchPhase
from runengine.invocation.errors import InvocationContractError, InvocationInfrastructureError

from lumora.bootstrap.worker_context import get_worker_runtime, run_on_runtime_loop
from lumora.bootstrap.worker_support_activities import (
    encode_budget_exceeded,
    notify_fail_fast_if_needed,
)
from lumora.budgets.errors import BudgetExceededError, DeadlineExceededError
from lumora.executions.gateway.errors import GatewayAccessDeniedError, GatewayPolicyDeniedError
from lumora.programs.blobs import hydrate_json_refs, spill_json_if_large
from lumora.sdk import DispatchPhase, FailureKind


def _failure_dict(
    *,
    kind: FailureKind,
    message: str,
    dispatch_phase: DispatchPhase,
    retryable: bool,
    budget_exceeded: dict[str, JsonValue] | None = None,
) -> dict[str, JsonValue]:
    out: dict[str, JsonValue] = {
        "succeeded": False,
        "output": None,
        "error_message": message,
        "failure_kind": kind.value,
        "dispatch_phase": dispatch_phase.value,
        "retryable": retryable,
    }
    if budget_exceeded is not None:
        out["budget_exceeded"] = budget_exceeded
    return out


def _map_engine_phase(phase: EngineDispatchPhase | None) -> DispatchPhase:
    if phase is EngineDispatchPhase.PRE_DISPATCH:
        return DispatchPhase.PRE_DISPATCH
    if phase is EngineDispatchPhase.DISPATCHED:
        return DispatchPhase.DISPATCHED
    return DispatchPhase.UNKNOWN


async def _translate_dispatch_exception(
    exc: Exception,
    *,
    worker_services: Any,
    root_execution_id: str,
    operation_key: str,
) -> dict[str, JsonValue]:
    if isinstance(exc, TimeoutError):
        return _failure_dict(
            kind=FailureKind.DEADLINE_EXCEEDED,
            message=f"Operation {operation_key!r} timed out",
            dispatch_phase=DispatchPhase.UNKNOWN,
            retryable=False,
        )
    if isinstance(exc, BudgetExceededError):
        await run_on_runtime_loop(
            worker_services,
            notify_fail_fast_if_needed(
                worker_services, root_execution_id=root_execution_id, exc=exc
            ),
        )
        return _failure_dict(
            kind=FailureKind.BUDGET_EXCEEDED,
            message=str(exc),
            dispatch_phase=DispatchPhase.PRE_DISPATCH,
            retryable=False,
            budget_exceeded=encode_budget_exceeded(exc),
        )
    if isinstance(exc, DeadlineExceededError):
        return _failure_dict(
            kind=FailureKind.DEADLINE_EXCEEDED,
            message=str(exc),
            dispatch_phase=DispatchPhase.PRE_DISPATCH,
            retryable=False,
        )
    if isinstance(exc, (GatewayPolicyDeniedError, GatewayAccessDeniedError)):
        return _failure_dict(
            kind=FailureKind.POLICY_DENIED,
            message=str(exc),
            dispatch_phase=DispatchPhase.PRE_DISPATCH,
            retryable=False,
        )
    if isinstance(exc, (InvocationContractError, InvocationInfrastructureError)):
        phase = _map_engine_phase(exc.failure.dispatch_phase if exc.failure is not None else None)
        retryable = bool(
            isinstance(exc, InvocationInfrastructureError)
            and (exc.failure is None or exc.failure.retryable is not False)
        )
        kind = (
            FailureKind.PRE_DISPATCH_ERROR
            if phase is DispatchPhase.PRE_DISPATCH
            else FailureKind.EXECUTION_ERROR
        )
        return _failure_dict(
            kind=kind, message=str(exc) or type(exc).__name__,
            dispatch_phase=phase, retryable=retryable,
        )
    raise exc


async def dispatch_admitted_step_activity(
    *,
    admission_id: str,
    root_execution_id: str,
    execution_id: str,
    call_key: str,
    attempt: int = 1,
    slot_path: str | None,
    operation_key: str,
    input_data: dict[str, JsonValue],
    parent_budget_scope_ids: list[str] | None = None,
    budget_cap_microusd: int | None = None,
    timeout_seconds: float | None = None,
    gateway_url: str | None = None,
    inline_threshold_bytes: int = 32_768,
) -> dict[str, JsonValue]:
    """Worker activity executing one admitted Zero-Vault attempt with worker-side Claim-Check."""
    worker_services = get_worker_runtime()

    async def _run() -> dict[str, JsonValue]:
        scope_id = await worker_services.remote_dispatcher.external_steps.resolve_blob_scope(
            admission_id
        )
        hydrated_in = await hydrate_json_refs(
            input_data, worker_services.blob_store, scope_id=scope_id
        )
        eff_input = hydrated_in if isinstance(hydrated_in, dict) else dict(input_data)
        res = await worker_services.remote_dispatcher.execute_admitted_operation(
            admission_id=admission_id, execution_id=execution_id, call_key=call_key,
            attempt=attempt, slot_path=slot_path, operation_key=operation_key,
            input_data=eff_input, parent_budget_scope_ids=parent_budget_scope_ids,
            budget_cap_microusd=budget_cap_microusd, timeout_seconds=timeout_seconds,
            gateway_url=gateway_url or worker_services.gateway_url, mark_terminal=False,
        )
        spilled_out = (
            await spill_json_if_large(
                res.output,
                worker_services.blob_store,
                threshold_bytes=inline_threshold_bytes,
                scope_id=scope_id,
            )
            if res.succeeded
            else None
        )
        return {
            "succeeded": res.succeeded, "output": spilled_out,
            "error_message": res.error_message, "failure_kind": FailureKind.EXECUTION_ERROR.value,
            "dispatch_phase": res.dispatch_phase.value, "retryable": res.retryable,
        }

    try:
        return await run_on_runtime_loop(worker_services, _run())
    except (
        TimeoutError,
        BudgetExceededError,
        DeadlineExceededError,
        GatewayPolicyDeniedError,
        GatewayAccessDeniedError,
        InvocationContractError,
        InvocationInfrastructureError,
    ) as exc:
        return await _translate_dispatch_exception(
            exc, worker_services=worker_services,
            root_execution_id=root_execution_id, operation_key=operation_key,
        )


async def prepare_named_env_step_activity(
    *,
    admission_id: str,
    root_execution_id: str,
    namespace: str,
    workflow_id: str,
    execution_id: str,
    call_key: str,
    attempt: int = 1,
    slot_path: str | None,
    operation_key: str,
    parent_budget_scope_ids: list[str] | None = None,
    budget_cap_microusd: int | None = None,
    env_owner_workflow_id: str | None = None,
    env_owner_name: str | None = None,
    gateway_url: str | None,
) -> dict[str, JsonValue]:
    """Verify approval, reserve budget, record occurrence start & register RE-09b step lease."""
    worker_services = get_worker_runtime()
    try:
        lease = await run_on_runtime_loop(
            worker_services,
            worker_services.remote_dispatcher.external_steps.begin_step(
                admission_id=admission_id,
                execution_id=execution_id,
                call_key=call_key,
                attempt=attempt,
                slot_path=slot_path,
                operation_key=operation_key,
                namespace=namespace,
                workflow_id=workflow_id,
                parent_budget_scope_ids=parent_budget_scope_ids,
                budget_cap_microusd=budget_cap_microusd,
                env_owner_workflow_id=env_owner_workflow_id,
                env_owner_name=env_owner_name,
                gateway_url=gateway_url or worker_services.gateway_url,
            ),
        )
    except BudgetExceededError as exc:
        await run_on_runtime_loop(
            worker_services,
            notify_fail_fast_if_needed(
                worker_services, root_execution_id=root_execution_id, exc=exc
            ),
        )
        return {"ok": False, "budget_exceeded": encode_budget_exceeded(exc)}
    return {
        "ok": True,
        "slot_path": lease.slot_path,
        "owns_ledger_key": lease.owns_ledger_key,
        "lease_id": lease.lease_id,
        "operation_key": lease.operation_key,
        "config": lease.config,
        "owner_id": lease.owner_id,
    }


async def finalize_named_env_step_activity(
    *,
    admission_id: str,
    namespace: str,
    workflow_id: str,
    execution_id: str,
    call_key: str,
    attempt: int = 1,
    lease_id: str | None = None,
    slot_path: str,
    succeeded: bool,
    cancelled: bool = False,
    dispatch_phase: str | None = None,
    raw_value: Any = None,
    error_message: str | None = None,
    owns_ledger_key: bool = False,
    inline_threshold_bytes: int = 32_768,
) -> dict[str, JsonValue]:
    """Close/revoke step AttemptToken, scrub & spill output, settle budget & record finish."""
    worker_services = get_worker_runtime()
    phase = DispatchPhase(dispatch_phase) if dispatch_phase is not None else None

    async def _finish() -> dict[str, JsonValue]:
        scrubbed_out, scrubbed_err = (
            await worker_services.remote_dispatcher.external_steps.finish_step(
                admission_id=admission_id,
                execution_id=execution_id,
                call_key=call_key,
                attempt=attempt,
                lease_id=lease_id,
                slot_path=slot_path,
                namespace=namespace,
                workflow_id=workflow_id,
                succeeded=succeeded,
                cancelled=cancelled,
                dispatch_phase=phase,
                raw_value=raw_value,
                error_message=error_message,
                owns_ledger_key=owns_ledger_key,
            )
        )
        scope_id = await worker_services.remote_dispatcher.external_steps.resolve_blob_scope(
            admission_id
        )
        spilled_out = (
            await spill_json_if_large(
                scrubbed_out,
                worker_services.blob_store,
                threshold_bytes=inline_threshold_bytes,
                scope_id=scope_id,
            )
            if succeeded
            else None
        )
        return {"output": spilled_out, "error_message": scrubbed_err}

    return await run_on_runtime_loop(worker_services, _finish())


async def reconcile_admitted_step_activity(
    *,
    admission_id: str,
    execution_id: str,
    call_key: str,
    attempt: int,
    slot_path: str | None,
    operation_key: str,
    input_data: dict[str, JsonValue],
    parent_budget_scope_ids: list[str] | None = None,
    gateway_url: str | None = None,
) -> dict[str, JsonValue]:
    """Run @op.reconcile strictly through verified placement & scoped Zero-Vault receiver."""
    worker_services = get_worker_runtime()

    async def _run() -> dict[str, JsonValue]:
        scope_id = await worker_services.remote_dispatcher.external_steps.resolve_blob_scope(
            admission_id
        )
        hydrated_in = await hydrate_json_refs(
            input_data, worker_services.blob_store, scope_id=scope_id
        )
        eff_input = hydrated_in if isinstance(hydrated_in, dict) else dict(input_data)
        rec = await worker_services.remote_dispatcher.reconcile_admitted_operation(
            admission_id=admission_id,
            execution_id=execution_id,
            call_key=call_key,
            attempt=attempt,
            slot_path=slot_path,
            operation_key=operation_key,
            input_data=eff_input,
            parent_budget_scope_ids=parent_budget_scope_ids,
            gateway_url=gateway_url or worker_services.gateway_url,
        )
        return rec.model_dump(mode="json")

    return await run_on_runtime_loop(worker_services, _run())


async def prepare_named_env_reconcile_activity(
    *,
    admission_id: str,
    namespace: str,
    workflow_id: str,
    execution_id: str,
    call_key: str,
    attempt: int,
    slot_path: str | None,
    operation_key: str,
    parent_budget_scope_ids: list[str] | None = None,
    env_owner_workflow_id: str | None = None,
    env_owner_name: str | None = None,
    gateway_url: str | None = None,
) -> dict[str, JsonValue]:
    """Register a separately scoped RE-09b reconcile lease inside the retained environment."""
    worker_services = get_worker_runtime()
    lease = await run_on_runtime_loop(
        worker_services,
        worker_services.remote_dispatcher.external_steps.begin_named_env_reconcile(
            admission_id=admission_id,
            execution_id=execution_id,
            call_key=call_key,
            attempt=attempt,
            slot_path=slot_path,
            operation_key=operation_key,
            namespace=namespace,
            workflow_id=workflow_id,
            parent_budget_scope_ids=parent_budget_scope_ids,
            env_owner_workflow_id=env_owner_workflow_id,
            env_owner_name=env_owner_name,
            gateway_url=gateway_url or worker_services.gateway_url,
        ),
    )
    return {
        "slot_path": lease.slot_path,
        "lease_id": lease.lease_id,
        "operation_key": lease.operation_key,
        "config": lease.config,
        "owner_id": lease.owner_id,
    }


async def finalize_named_env_reconcile_activity(
    *,
    admission_id: str,
    namespace: str,
    workflow_id: str,
    execution_id: str,
    call_key: str,
    attempt: int,
    lease_id: str,
    succeeded: bool,
    raw_value: Any = None,
    error_message: str | None = None,
) -> dict[str, JsonValue]:
    """Close reconcile AttemptToken, settle budget hold if authoritative, and pop lease."""
    worker_services = get_worker_runtime()
    rec = await run_on_runtime_loop(
        worker_services,
        worker_services.remote_dispatcher.external_steps.finish_named_env_reconcile(
            admission_id=admission_id,
            execution_id=execution_id,
            call_key=call_key,
            attempt=attempt,
            lease_id=lease_id,
            namespace=namespace,
            workflow_id=workflow_id,
            succeeded=succeeded,
            raw_value=raw_value,
            error_message=error_message,
        ),
    )
    return rec.model_dump(mode="json")
