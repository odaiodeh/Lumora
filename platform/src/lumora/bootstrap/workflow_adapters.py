"""Temporal-safe workflow adapters for deadlines and durable Claim-Check blobs."""

import asyncio
import base64
import hashlib
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from contextlib import asynccontextmanager, suppress
from typing import Any

from pydantic import JsonValue
from runengine.coordination.ports import CoordinationOperations
from runengine.invocation.errors import InvocationApplicationError
from runengine.invocation.models import InvocationRequest

from lumora.bootstrap.worker_support_activities import (
    close_step_approval_activity,
    ensure_step_approval_activity,
    load_blob_activity,
    poll_step_approval_activity,
    project_blob_activity,
    store_blob_activity,
)
from lumora.budgets.errors import (
    BudgetDimension,
    BudgetExceededError,
    BudgetExhaustionMode,
    DeadlineExceededError,
)
from lumora.executions.domain.budgets import WorkLimit, WorkLimitExceeded
from lumora.operations.adapters.run_engine import map_engine_failure
from lumora.programs.adapters.run_engine_environments import parse_declared_environments
from lumora.programs.adapters.run_engine_support import (
    PinnedChildRevision,
    PinnedOperationDelivery,
)
from lumora.programs.errors import ProgramExecutionError
from lumora.sdk import (
    BudgetPort,
    DispatchPhase,
    Effects,
    ExecutionFailure,
    FailureKind,
    OwnedEnvironmentSpec,
)

_APPROVAL_POLL_SLICE_SECONDS = 2.0


def parse_pinned_closure(
    payload: Mapping[str, Any],
) -> tuple[dict[str, PinnedChildRevision], dict[str, PinnedOperationDelivery]]:
    """Deserialize pinned child revisions and operation delivery policies from coordinator input."""
    revs = {
        str(k): PinnedChildRevision(
            coordinator_key=str(v["coordinator_key"]),
            config=dict(v["config"]),
            owner_id=str(v["owner_id"]),
        )
        for k, v in (payload.get("pinned_revisions") or {}).items()
    }
    delivery = {
        str(k): PinnedOperationDelivery(
            effects=Effects(str(v["effects"])),
            supports_reconcile=bool(v.get("supports_reconcile", False)),
        )
        for k, v in (payload.get("pinned_operation_delivery") or {}).items()
    }
    return revs, delivery


def decode_budget_exceeded(data: Mapping[str, Any]) -> BudgetExceededError:
    """Reconstruct typed BudgetExceededError returned across Temporal activity boundaries."""
    return BudgetExceededError(
        scope_id=str(data["scope_id"]),
        dimension=BudgetDimension(str(data["dimension"])),
        exhaustion_mode=BudgetExhaustionMode(str(data["exhaustion_mode"])),
        requested=int(data["requested"]),
        remaining=int(data["remaining"]),
        message=str(data.get("message") or ""),
    )


def translate_engine_budget_error(exc: BaseException) -> BaseException:
    """Translate Run Engine FailureDescriptor budget/deadline/work-limit errors to domain errors."""
    if not isinstance(exc, InvocationApplicationError):
        return exc
    failure = exc.failure
    if failure.matches(BudgetExceededError) and "scope_id" in failure.details:
        return decode_budget_exceeded(failure.details)
    if failure.matches(DeadlineExceededError):
        return DeadlineExceededError(failure.message)
    if failure.matches(WorkLimitExceeded) and "dimension" in failure.details:
        return WorkLimitExceeded(WorkLimit(str(failure.details["dimension"])))
    return exc


def qualify_slot_path(slot_prefix: str, local_slot: str | None) -> str | None:
    """Join parent slot prefix and local slot using '/' for pinned children, '.' for inline."""
    if not local_slot:
        return slot_prefix or None
    if not slot_prefix:
        return local_slot
    if slot_prefix.endswith(".inline"):
        return f"{slot_prefix}.{local_slot}"
    return f"{slot_prefix}/{local_slot}"


def build_env_owner_map(
    ops: CoordinationOperations, payload: Mapping[str, Any]
) -> dict[str, tuple[str, str]]:
    """Map each local environment name to its owning (workflow_id, owner_env_name)."""
    raw_owners = payload.get("env_owners")
    owners: dict[str, tuple[str, str]] = {}
    if isinstance(raw_owners, Mapping):
        for name, item in raw_owners.items():
            if isinstance(item, (list, tuple)) and len(item) == 2:
                owners[str(name)] = (str(item[0]), str(item[1]))
    for name, spec in parse_declared_environments(payload.get("config")).items():
        if isinstance(spec, OwnedEnvironmentSpec):
            owners[name] = (ops.run_id, name)
    return owners


def failure_from_engine_error(exc: Exception) -> ExecutionFailure:
    """Convert an Invocation* engine exception into a portable Lumora ExecutionFailure."""
    raw_failure = getattr(exc, "failure", None)
    if raw_failure is not None:
        return map_engine_failure(raw_failure)
    return ExecutionFailure(
        kind=FailureKind.EXECUTION_ERROR,
        message=str(exc) or type(exc).__name__,
        dispatch_phase=DispatchPhase.UNKNOWN,
        retryable=False,
    )


async def await_shielded_cleanup(work: Awaitable[Any]) -> None:
    """Drain an async cleanup activity to completion even under repeated cancellation."""
    task = asyncio.ensure_future(work)
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            continue
        except BaseException:
            return
    with suppress(BaseException):
        task.result()


async def run_workflow_activity(
    ops: CoordinationOperations,
    fn: Any,
    inv_id: str,
    kwargs: dict[str, Any],
    err_label: str,
    *,
    max_attempts: int = 1,
    start_to_close_timeout: float | None = None,
) -> Any:
    """Execute one workflow helper activity with explicit retry & timeout policy."""
    req = InvocationRequest.create(
        fn,
        invocation_id=inv_id,
        kwargs=kwargs,
        max_attempts=max_attempts,
        start_to_close_timeout=start_to_close_timeout,
    )
    out = await ops.execute(req)
    if not out.success:
        raise ProgramExecutionError(out.failure.message if out.failure else err_label)
    return out.value


async def await_attempt_approval_loop(
    ops: CoordinationOperations,
    *,
    deadline_hook: WorkflowDeadlineBudgetHook,
    admission_id: str,
    execution_id: str,
    call_key: str,
    attempt: int,
    qualified_slot: str | None,
    operation_key: str,
) -> ExecutionFailure | None:
    """Durably wait for an attempt-scoped approval via worker-loss-resilient polling."""
    base_kwargs = {
        "admission_id": admission_id,
        "execution_id": execution_id,
        "call_key": call_key,
        "attempt": attempt,
        "slot_path": qualified_slot,
        "operation_key": operation_key,
    }
    approved = False
    close_reason = "approval_wait_closed"
    try:
        remaining = deadline_hook.check_deadline()
        init_timeout = min(30.0, max(1.0, remaining)) if remaining is not None else 30.0
        state = await run_workflow_activity(
            ops, ensure_step_approval_activity, f"{ops.run_id}:{call_key}:a{attempt}:apr-init",
            base_kwargs, "Step approval initialization failed",
            max_attempts=5, start_to_close_timeout=init_timeout,
        )
        poll_seq = 0
        while state.get("status") == "pending":
            remaining = deadline_hook.check_deadline()
            wait_s = (
                min(_APPROVAL_POLL_SLICE_SECONDS, max(0.05, remaining))
                if remaining is not None
                else _APPROVAL_POLL_SLICE_SECONDS
            )
            poll_timeout = (
                min(wait_s + 15.0, max(1.0, remaining))
                if remaining is not None
                else wait_s + 15.0
            )
            poll_seq += 1
            state = await run_workflow_activity(
                ops, poll_step_approval_activity,
                f"{ops.run_id}:{call_key}:a{attempt}:apr-poll:{poll_seq}",
                {**base_kwargs, "wait_seconds": wait_s}, "Step approval poll failed",
                max_attempts=5, start_to_close_timeout=poll_timeout,
            )
        if state.get("status") == "approved":
            approved = True
            return None
        reason = str(state.get("detail") or f"Approval denied for {operation_key!r}")
        close_reason = reason
        return ExecutionFailure(
            kind=FailureKind.POLICY_DENIED,
            message=reason,
            dispatch_phase=DispatchPhase.PRE_DISPATCH,
            retryable=False,
        )
    except asyncio.CancelledError:
        close_reason = "approval_wait_cancelled"
        raise
    except DeadlineExceededError as exc:
        close_reason = str(exc) or "approval_wait_deadline_exceeded"
        raise
    finally:
        if not approved:
            await await_shielded_cleanup(
                run_workflow_activity(
                    ops, close_step_approval_activity,
                    f"{ops.run_id}:{call_key}:a{attempt}:apr-close",
                    {**base_kwargs, "reason": close_reason},
                    "Step approval cleanup failed",
                    max_attempts=3, start_to_close_timeout=15.0,
                )
            )


class WorkflowDeadlineBudgetHook:
    """Deterministic ExecutionBudgetHook enforcing wall deadlines inside Temporal workflows."""

    def __init__(
        self,
        ops: CoordinationOperations,
        *,
        deadline_epoch_ms: int | None,
        scope_ids: tuple[str, ...] = (),
    ) -> None:
        self._ops = ops
        self._deadline_epoch_ms = deadline_epoch_ms
        self._scope_ids = scope_ids

    @property
    def deadline_epoch_ms(self) -> int | None:
        return self._deadline_epoch_ms

    @property
    def scope_ids(self) -> tuple[str, ...]:
        return self._scope_ids

    def check_deadline(self) -> float | None:
        if self._deadline_epoch_ms is None:
            return None
        now_ms = int(self._ops.now().timestamp() * 1000)
        remaining = (self._deadline_epoch_ms - now_ms) / 1000.0
        if remaining <= 0.0:
            raise DeadlineExceededError("Execution wall deadline expired")
        return remaining

    def remaining_timeout(self, requested_timeout_seconds: float | None) -> float | None:
        remaining = self.check_deadline()
        if remaining is None:
            return requested_timeout_seconds
        if requested_timeout_seconds is None:
            return remaining
        return min(float(requested_timeout_seconds), remaining)

    @asynccontextmanager
    async def track_task(self, task: asyncio.Task[object] | None = None) -> AsyncIterator[None]:
        del task
        yield

    async def reserve(self, *, execution_id: str, call_key: str, attempt: int) -> None:
        del execution_id, call_key, attempt
        self.check_deadline()

    def make_attempt_budget_port(
        self, *, execution_id: str, call_key: str, attempt: int
    ) -> BudgetPort:
        del execution_id, call_key, attempt
        raise NotImplementedError("Admitted workflows reserve budgets on worker activities")

    async def settle(
        self, *, execution_id: str, call_key: str, attempt: int, succeeded: bool,
        actual_cost_microusd: int | None, actual_tokens: int, dispatch_phase: DispatchPhase,
    ) -> None:
        del execution_id, call_key, attempt, succeeded, actual_cost_microusd, actual_tokens
        del dispatch_phase

    async def reconcile_hold(
        self, *, execution_id: str, call_key: str, attempt: int,
        actual_cost_microusd: int | None, actual_tokens: int | None, receipt_id: str,
    ) -> None:
        del execution_id, call_key, attempt, actual_cost_microusd, actual_tokens, receipt_id

    def for_child(self, child_execution_id: str) -> WorkflowDeadlineBudgetHook:
        del child_execution_id
        return self

    async def with_call_cap(
        self, *, scope_key: str, max_cost_microusd: int
    ) -> WorkflowDeadlineBudgetHook:
        del scope_key, max_cost_microusd
        return self

    async def bounded_sleep(
        self, seconds: float, sleep_fn: Callable[[float], Awaitable[None]]
    ) -> None:
        if seconds <= 0:
            self.check_deadline()
            return
        remaining = self.check_deadline()
        if remaining is None:
            await sleep_fn(seconds)
            return
        if seconds > remaining:
            await sleep_fn(remaining)
            raise DeadlineExceededError("Execution wall deadline expired during wait")
        await sleep_fn(seconds)


class ActivityBlobStore:
    """Temporal-safe BlobStore delegating scoped Claim-Check reads/writes/projections to worker."""

    def __init__(self, ops: CoordinationOperations, *, admission_id: str) -> None:
        self._ops = ops
        self._admission_id = admission_id
        self._seq = 0

    async def put(
        self, payload: bytes, *, media_type: str = "application/json", scope_id: str | None = None
    ) -> str:
        del scope_id
        self._seq += 1
        digest = hashlib.sha256(payload).hexdigest()[:16]
        req = InvocationRequest.create(
            store_blob_activity,
            invocation_id=f"{self._ops.run_id}:blob:put:{digest}:{self._seq}",
            kwargs={
                "admission_id": self._admission_id,
                "payload_b64": base64.b64encode(payload).decode("ascii"),
                "media_type": media_type,
            },
            max_attempts=1,
        )
        out = await self._ops.execute(req)
        if not out.success:
            raise ProgramExecutionError(
                out.failure.message if out.failure else "Durable blob store put failed"
            )
        return str(out.value)

    async def get(self, ref: str, *, scope_id: str | None = None) -> bytes:
        del scope_id
        self._seq += 1
        req = InvocationRequest.create(
            load_blob_activity,
            invocation_id=f"{self._ops.run_id}:blob:get:{self._seq}",
            kwargs={"admission_id": self._admission_id, "ref": ref},
            max_attempts=1,
        )
        out = await self._ops.execute(req)
        if not out.success:
            raise ProgramExecutionError(
                out.failure.message if out.failure else "Durable blob store get failed"
            )
        return base64.b64decode(str(out.value).encode("ascii"))

    async def project(
        self, *, ref: str, sha256: str, path: tuple[str, ...], threshold_bytes: int
    ) -> JsonValue:
        """Extract a bounded field from a spilled blob on the worker without returning raw data."""
        self._seq += 1
        req = InvocationRequest.create(
            project_blob_activity,
            invocation_id=f"{self._ops.run_id}:blob:proj:{self._seq}",
            kwargs={
                "admission_id": self._admission_id,
                "ref": ref,
                "sha256": sha256,
                "path": list(path),
                "threshold_bytes": threshold_bytes,
            },
            max_attempts=1,
        )
        out = await self._ops.execute(req)
        if not out.success:
            raise ProgramExecutionError(
                out.failure.message if out.failure else "Durable blob projection failed"
            )
        return out.value
