"""Worker support activities for approvals, blobs, child lifecycle, recovery & lineage close."""

import base64
from contextlib import suppress
from typing import Any

from pydantic import JsonValue

from lumora.bootstrap.worker_context import get_worker_runtime, run_on_runtime_loop
from lumora.budgets.errors import BudgetExceededError, BudgetExhaustionMode
from lumora.executions.domain.budgets import WorkLimitExceeded
from lumora.executions.gateway.adapters.run_engine_envelope import AttemptDispatchRegistration
from lumora.programs.blobs import project_json_blob
from lumora.programs.occurrences import StepOccurrenceStatus
from lumora.sdk import DispatchPhase


def encode_budget_exceeded(exc: BudgetExceededError) -> dict[str, JsonValue]:
    """Serialize typed BudgetExceededError across Temporal activity boundaries."""
    return {
        "scope_id": exc.scope_id,
        "dimension": exc.dimension.value,
        "exhaustion_mode": exc.exhaustion_mode.value,
        "requested": exc.requested,
        "remaining": exc.remaining,
        "message": str(exc),
    }


async def notify_fail_fast_if_needed(
    worker_services: Any, *, root_execution_id: str, exc: BudgetExceededError
) -> None:
    """Publish CancelFrame to active siblings when FAIL_FAST budget scope exhausts."""
    if exc.exhaustion_mode is BudgetExhaustionMode.FAIL_FAST:
        await worker_services.gateway.cancel_scope_siblings(
            root_execution_id, exc.scope_id, str(exc)
        )


async def ensure_step_approval_activity(
    *,
    admission_id: str,
    execution_id: str,
    call_key: str,
    attempt: int,
    slot_path: str | None,
    operation_key: str,
) -> dict[str, JsonValue]:
    """Idempotently persist or inspect an attempt-scoped step approval in AttemptGateway."""
    worker_services = get_worker_runtime()
    status, detail = await run_on_runtime_loop(
        worker_services,
        worker_services.remote_dispatcher.external_steps.ensure_step_approval(
            admission_id=admission_id,
            execution_id=execution_id,
            call_key=call_key,
            attempt=attempt,
            slot_path=slot_path,
            operation_key=operation_key,
        ),
    )
    return {"status": status, "detail": detail}


async def poll_step_approval_activity(
    *,
    admission_id: str,
    execution_id: str,
    call_key: str,
    attempt: int,
    slot_path: str | None,
    operation_key: str,
    wait_seconds: float = 2.0,
) -> dict[str, JsonValue]:
    """Short bounded poll for an attempt-scoped approval decision (worker-loss resilient)."""
    worker_services = get_worker_runtime()
    status, detail = await run_on_runtime_loop(
        worker_services,
        worker_services.remote_dispatcher.external_steps.poll_step_approval(
            admission_id=admission_id,
            execution_id=execution_id,
            call_key=call_key,
            attempt=attempt,
            slot_path=slot_path,
            operation_key=operation_key,
            wait_seconds=wait_seconds,
        ),
    )
    return {"status": status, "detail": detail}


async def close_step_approval_activity(
    *,
    admission_id: str,
    execution_id: str,
    call_key: str,
    attempt: int,
    slot_path: str | None,
    operation_key: str,
    reason: str = "approval_wait_closed",
) -> bool:
    """Close an active synthetic step approval session on cancellation or deadline expiry."""
    worker_services = get_worker_runtime()
    await run_on_runtime_loop(
        worker_services,
        worker_services.remote_dispatcher.external_steps.close_step_approval(
            admission_id=admission_id,
            execution_id=execution_id,
            call_key=call_key,
            attempt=attempt,
            slot_path=slot_path,
            operation_key=operation_key,
            reason=reason,
        ),
    )
    return True


async def recover_admitted_step_activity(
    *,
    admission_id: str,
    execution_id: str,
    call_key: str,
    attempt: int,
    slot_path: str | None,
    dispatch_phase: str,
    cancelled: bool = False,
    error_message: str | None = None,
) -> bool:
    """Idempotently revoke active attempt & settle RESERVED budget after outer activity failure."""
    worker_services = get_worker_runtime()
    await run_on_runtime_loop(
        worker_services,
        worker_services.remote_dispatcher.external_steps.recover_step_after_activity_failure(
            admission_id=admission_id,
            execution_id=execution_id,
            call_key=call_key,
            attempt=attempt,
            slot_path=slot_path,
            dispatch_phase=DispatchPhase(dispatch_phase),
            cancelled=cancelled,
            error_message=error_message,
        ),
    )
    return True


async def close_step_lineage_activity(*, execution_id: str, call_key: str) -> bool:
    """Mark an attempt lineage terminal once the workflow retry/reconcile policy finishes."""
    worker_services = get_worker_runtime()
    await run_on_runtime_loop(
        worker_services,
        worker_services.gateway.close_attempt_lineage(
            execution_id=execution_id, call_key=call_key
        ),
    )
    return True


async def register_child_coordinator_activity(
    *,
    admission_id: str,
    root_execution_id: str,
    namespace: str,
    workflow_id: str,
    parent_execution_id: str,
    call_key: str,
    occ_key: str | None = None,
    target_label: str = "program",
    slot_path: str | None,
    parent_budget_scope_ids: list[str] | None = None,
    budget_cap_microusd: int | None = None,
    deadline_epoch_ms: int | None,
    gateway_url: str | None,
    relative_depth: int = 1,
) -> dict[str, JsonValue]:
    """Reserve WorkKind.CHILD, attach BudgetScope, register origin & record child start."""
    worker_services = get_worker_runtime()
    ext = worker_services.remote_dispatcher.external_steps

    async def _register() -> dict[str, JsonValue]:
        await ext.reserve_child_work_limit(
            admission_id=admission_id,
            parent_execution_id=parent_execution_id,
            child_workflow_id=workflow_id,
            call_key=call_key,
            relative_depth=relative_depth,
        )
        child_scopes = await ext.attach_child_budget_scope(
            admission_id=admission_id,
            child_workflow_id=workflow_id,
            budget_cap_microusd=budget_cap_microusd,
            parent_budget_scope_ids=parent_budget_scope_ids,
        )
        reg = AttemptDispatchRegistration(
            execution_id=workflow_id,
            admission_id=admission_id,
            call_key=call_key,
            slot_path=slot_path,
            budget_scope_ids=child_scopes or None,
            deadline_epoch_ms=deadline_epoch_ms,
            gateway_url=gateway_url or worker_services.gateway_url,
            mint_envelope=False,
        )
        await worker_services.envelope_provider.register_pending_workflow(
            namespace=namespace, workflow_id=workflow_id, registration=reg
        )
        try:
            await ext.record_child_program_start(
                admission_id=admission_id,
                execution_id=parent_execution_id,
                occ_key=occ_key or call_key,
                call_key=call_key,
                target_key=target_label,
                child_execution_id=workflow_id,
            )
        except BaseException:
            with suppress(BaseException):
                await worker_services.envelope_provider.complete_workflow(
                    namespace=namespace,
                    workflow_id=workflow_id,
                    succeeded=False,
                    mark_terminal=False,
                    reason="child_registration_failed",
                )
            raise
        return {"ok": True, "budget_scope_ids": list(child_scopes)}

    try:
        return await run_on_runtime_loop(worker_services, _register())
    except BudgetExceededError as exc:
        await run_on_runtime_loop(
            worker_services,
            notify_fail_fast_if_needed(
                worker_services, root_execution_id=root_execution_id, exc=exc
            ),
        )
        return {"ok": False, "budget_exceeded": encode_budget_exceeded(exc)}
    except WorkLimitExceeded as exc:
        return {"ok": False, "work_limit_exceeded": exc.dimension.value}


async def complete_child_coordinator_activity(
    *,
    admission_id: str,
    namespace: str,
    workflow_id: str,
    parent_execution_id: str,
    call_key: str,
    occ_key: str | None = None,
    status: str = "completed",
    succeeded: bool,
    reason: str = "child_completed",
) -> bool:
    """Close child origin, revoke lingering step leases & record child-Program finish."""
    worker_services = get_worker_runtime()

    async def _complete() -> None:
        await worker_services.remote_dispatcher.external_steps.complete_workflow_cleanup(
            namespace=namespace,
            workflow_id=workflow_id,
            succeeded=succeeded,
            cancelled=(StepOccurrenceStatus(status) is StepOccurrenceStatus.CANCELLED),
            reason=reason,
        )
        await worker_services.remote_dispatcher.external_steps.record_child_program_finish(
            admission_id=admission_id,
            execution_id=parent_execution_id,
            occ_key=occ_key or call_key,
            call_key=call_key,
            status=StepOccurrenceStatus(status),
            child_execution_id=workflow_id,
            error_message=None if succeeded else reason,
        )

    await run_on_runtime_loop(worker_services, _complete())
    return True


async def store_blob_activity(
    *, admission_id: str, payload_b64: str, media_type: str = "application/json"
) -> str:
    """Persist a Claim-Check blob into the worker's scoped durable BlobStore."""
    worker_services = get_worker_runtime()
    raw = base64.b64decode(payload_b64.encode("ascii"))

    async def _store() -> str:
        scope_id = await worker_services.remote_dispatcher.external_steps.resolve_blob_scope(
            admission_id
        )
        return await worker_services.blob_store.put(raw, media_type=media_type, scope_id=scope_id)

    return await run_on_runtime_loop(worker_services, _store())


async def load_blob_activity(*, admission_id: str, ref: str) -> str:
    """Load an execution-scoped Claim-Check blob from the worker's durable BlobStore."""
    worker_services = get_worker_runtime()

    async def _load() -> bytes:
        scope_id = await worker_services.remote_dispatcher.external_steps.resolve_blob_scope(
            admission_id
        )
        return await worker_services.blob_store.get(ref, scope_id=scope_id)

    raw = await run_on_runtime_loop(worker_services, _load())
    return base64.b64encode(raw).decode("ascii")


async def project_blob_activity(
    *,
    admission_id: str,
    ref: str,
    sha256: str,
    path: list[str],
    threshold_bytes: int = 32_768,
) -> JsonValue:
    """Project a dotted path from a scoped Claim-Check blob strictly on the worker."""
    worker_services = get_worker_runtime()

    async def _project() -> JsonValue:
        scope_id = await worker_services.remote_dispatcher.external_steps.resolve_blob_scope(
            admission_id
        )
        return await project_json_blob(
            worker_services.blob_store,
            ref=ref,
            sha256=sha256,
            path=tuple(path),
            threshold_bytes=threshold_bytes,
            scope_id=scope_id,
        )

    return await run_on_runtime_loop(worker_services, _project())
