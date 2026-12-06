"""Zero-Vault receiver OperationContext with full-lifecycle control pump (DP9, K-09, S-05)."""

import asyncio
from collections.abc import AsyncIterator, Callable, Mapping
from contextlib import asynccontextmanager, suppress
from uuid import UUID

from pydantic import BaseModel, JsonValue

from lumora.executions.gateway.adapters.http_client import GatewayHttpClient
from lumora.executions.gateway.adapters.receiver_resources import (
    EGRESS_PROXY_HANDLE_PREFIX,
    GatewayEgressHttpClientPool,
    GatewayProxyConnectionTokenPort,
    GatewayResourceStore,
)
from lumora.executions.gateway.control import (
    ApprovalFrame,
    BudgetTopupFrame,
    CancelFrame,
    ControlPollResponse,
)
from lumora.executions.gateway.errors import GatewayError
from lumora.executions.gateway.models import GatewayEventItem
from lumora.operations.context import LocalCancelPort, LocalTracePort, RecordedEvent
from lumora.operations.taint import TaintRedactor
from lumora.sdk import (
    ApprovalDecision,
    ApprovalRequest,
    BudgetReport,
    CallInfo,
    StreamDelivery,
)

__all__ = [
    "EGRESS_PROXY_HANDLE_PREFIX",
    "GatewayEgressHttpClientPool",
    "GatewayOperationContext",
    "GatewayProxyConnectionTokenPort",
    "GatewayResourceStore",
]


class _GatewayEventSink:
    def __init__(
        self,
        client: GatewayHttpClient,
        redactor: TaintRedactor,
        *,
        delta_batch_size: int = 8,
    ) -> None:
        self._client = client
        self._redactor = redactor
        self._delta_batch_size = max(1, delta_batch_size)
        self._delta_buffer: list[GatewayEventItem] = []
        self._recorded: list[RecordedEvent] = []

    @property
    def recorded(self) -> tuple[RecordedEvent, ...]:
        return tuple(self._recorded)

    async def emit(
        self,
        event: BaseModel | Mapping[str, JsonValue],
        *,
        delivery: StreamDelivery = StreamDelivery.DURABLE,
        event_type: str | None = None,
    ) -> None:
        if isinstance(event, BaseModel):
            raw_payload = event.model_dump(mode="json")
            resolved_type = event_type or type(event).__name__
        else:
            raw_payload = dict(event)
            resolved_type = event_type or "event"
        clean_type = self._redactor.redact_text(resolved_type)
        clean_payload = self._redactor.redact_json(raw_payload)
        payload_dict = (
            clean_payload if isinstance(clean_payload, dict) else {"value": clean_payload}
        )
        self._recorded.append(
            RecordedEvent(
                sequence=len(self._recorded) + 1,
                event_type=clean_type,
                delivery=delivery,
                payload=payload_dict,
            )
        )
        item = GatewayEventItem(
            event_type=clean_type, delivery=delivery, payload=payload_dict
        )
        if delivery is StreamDelivery.DELTA:
            self._delta_buffer.append(item)
            if len(self._delta_buffer) >= self._delta_batch_size:
                await self.flush()
            return
        await self.flush()
        await self._client.emit_events((item,))

    async def flush(self) -> None:
        if not self._delta_buffer:
            return
        batch = tuple(self._delta_buffer)
        self._delta_buffer.clear()
        await self._client.emit_events(batch)


class _GatewaySecretPort:
    def __init__(
        self,
        client: GatewayHttpClient,
        redactor: TaintRedactor,
        *,
        egress_proxy_required: bool,
    ) -> None:
        self._client = client
        self._redactor = redactor
        self._proxy_required = egress_proxy_required

    async def get_secret(self, resource_id: UUID, field: str) -> str:
        resp = await self._client.redeem_secret(resource_id, field)
        self._redactor.register(resp.value)
        return resp.value

    async def get_bearer_token(self, connection_id: UUID) -> str:
        if self._proxy_required:
            return f"{EGRESS_PROXY_HANDLE_PREFIX}{connection_id}"
        resp = await self._client.mint_oauth_token(connection_id)
        self._redactor.register(resp.access_token)
        return resp.access_token


class _GatewayBudgetPort:
    def __init__(
        self,
        client: GatewayHttpClient,
        *,
        initial_remaining_microusd: int | None = None,
    ) -> None:
        self._client = client
        self._remaining: int | None = initial_remaining_microusd
        self._reports: list[BudgetReport] = []

    @property
    def reports(self) -> tuple[BudgetReport, ...]:
        return tuple(self._reports)

    def update_remaining(self, value: int | None) -> None:
        self._remaining = value

    async def remaining_microusd(self) -> int | None:
        return self._remaining

    async def request_topup(
        self, additional_microusd: int, *, additional_tokens: int = 0
    ) -> bool:
        resp = await self._client.request_budget_topup(
            additional_microusd, additional_tokens=additional_tokens
        )
        self._remaining = resp.remaining_microusd
        return resp.approved

    async def record_usage(self, report: BudgetReport) -> None:
        self._reports.append(report)
        resp = await self._client.record_budget_usage(report)
        self._remaining = resp.remaining_microusd


class _GatewayApprovalPort:
    def __init__(self, owner: GatewayOperationContext) -> None:
        self._owner = owner

    async def request(self, req: ApprovalRequest) -> ApprovalDecision:
        return await self._owner.request_and_wait_approval(req)


class GatewayOperationContext:
    """Inward OperationContext backed exclusively by /internal/attempt-gateway/* (K-09, S-05)."""

    def __init__(
        self,
        client: GatewayHttpClient,
        *,
        redactor: TaintRedactor | None = None,
        occurrence_key: str | None = None,
        initial_remaining_microusd: int | None = None,
        deadline_epoch_ms: int | None = None,
        egress_proxy_required: bool | None = None,
        control_poll_wait_seconds: float = 0.05,
        on_cancel: Callable[[str], None] | None = None,
    ) -> None:
        env = client.envelope
        self._client = client
        self._redactor = redactor or TaintRedactor((env.attempt_token.get_secret_value(),))
        proxy_req = (
            env.egress_proxy_required if egress_proxy_required is None else egress_proxy_required
        )
        self._call = CallInfo(
            root_execution_id=env.root_execution_id,
            execution_id=env.execution_id,
            call_key=env.call_key,
            attempt=env.attempt,
            deadline_epoch_ms=(
                deadline_epoch_ms if deadline_epoch_ms is not None else env.deadline_epoch_ms
            ),
            occurrence_key=occurrence_key,
        )
        self._events = _GatewayEventSink(client, self._redactor)
        self._approvals = _GatewayApprovalPort(self)
        self._secrets = _GatewaySecretPort(
            client, self._redactor, egress_proxy_required=proxy_req
        )
        self._budget = _GatewayBudgetPort(
            client, initial_remaining_microusd=initial_remaining_microusd
        )
        self._trace = LocalTracePort(self._redactor)
        self._cancel = LocalCancelPort()
        self._on_cancel = on_cancel
        self._after_seq = 0
        self._poll_wait = control_poll_wait_seconds
        self._approval_decisions: dict[str, ApprovalDecision] = {}
        self._approval_waiters: dict[str, asyncio.Event] = {}
        self._pump_task: asyncio.Task[None] | None = None
        self._pump_stopped = asyncio.Event()

    @property
    def redactor(self) -> TaintRedactor:
        return self._redactor

    @property
    def call(self) -> CallInfo:
        return self._call

    @property
    def events(self) -> _GatewayEventSink:
        return self._events

    @property
    def approvals(self) -> _GatewayApprovalPort:
        return self._approvals

    @property
    def secrets(self) -> _GatewaySecretPort:
        return self._secrets

    @property
    def budget(self) -> _GatewayBudgetPort:
        return self._budget

    @property
    def trace(self) -> LocalTracePort:
        return self._trace

    @property
    def cancel(self) -> LocalCancelPort:
        return self._cancel

    @property
    def after_seq(self) -> int:
        return self._after_seq

    def _wake_all_waiters(self) -> None:
        for ev in self._approval_waiters.values():
            ev.set()

    async def sync_control(self, *, wait_seconds: float = 0.0) -> ControlPollResponse:
        page = await self._client.poll_control(
            after_seq=self._after_seq, wait_seconds=wait_seconds
        )
        self._after_seq = page.next_after_seq
        for env in page.frames:
            frame = env.frame
            if isinstance(frame, CancelFrame):
                self._cancel.trigger()
                if self._on_cancel is not None:
                    self._on_cancel(frame.reason)
                self._wake_all_waiters()
            elif isinstance(frame, ApprovalFrame):
                self._approval_decisions[frame.approval_id] = frame.decision
                waiter = self._approval_waiters.get(frame.approval_id)
                if waiter is not None:
                    waiter.set()
            elif isinstance(frame, BudgetTopupFrame):
                if frame.remaining_microusd is not None:
                    self._budget.update_remaining(frame.remaining_microusd)
        return page

    async def _run_control_pump(self) -> None:
        try:
            while not self._pump_stopped.is_set():
                try:
                    await self.sync_control(wait_seconds=self._poll_wait)
                except asyncio.CancelledError:
                    raise
                except GatewayError:
                    self._cancel.trigger()
                    if self._on_cancel is not None:
                        self._on_cancel("Control downlink closed or AttemptToken revoked")
                    self._wake_all_waiters()
                    return
                await asyncio.sleep(0)
        finally:
            self._wake_all_waiters()

    async def request_and_wait_approval(self, req: ApprovalRequest) -> ApprovalDecision:
        """Submit approval and wait until ApprovalFrame, CancelFrame, or outer deadline."""
        submitted = await self._client.request_approval(req)
        if submitted.decision is not None:
            return submitted.decision
        waiter = self._approval_waiters.setdefault(submitted.approval_id, asyncio.Event())
        while True:
            self._cancel.check_cancelled()
            if submitted.approval_id in self._approval_decisions:
                return self._approval_decisions[submitted.approval_id]
            if self._pump_task is None or self._pump_task.done():
                await self.sync_control(wait_seconds=self._poll_wait)
                continue
            waiter.clear()
            if submitted.approval_id in self._approval_decisions:
                return self._approval_decisions[submitted.approval_id]
            self._cancel.check_cancelled()
            await waiter.wait()

    async def flush(self) -> None:
        await self._events.flush()

    @asynccontextmanager
    async def lifecycle(
        self, *, start_control_pump: bool = True
    ) -> AsyncIterator[GatewayOperationContext]:
        self._pump_stopped.clear()
        if start_control_pump:
            self._pump_task = asyncio.create_task(self._run_control_pump())
        try:
            yield self
        finally:
            self._pump_stopped.set()
            if self._pump_task is not None:
                self._pump_task.cancel()
                with suppress(asyncio.CancelledError):
                    await self._pump_task
                self._pump_task = None
            with suppress(GatewayError):
                await self.flush()
