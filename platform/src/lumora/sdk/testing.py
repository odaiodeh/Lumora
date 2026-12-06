"""Pure in-memory test doubles for capability plugins and v4 tests (zero external deps)."""

import asyncio
from collections.abc import Awaitable, Callable, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Any
from uuid import UUID

from pydantic import BaseModel, JsonValue

from lumora.sdk.context import ApprovalDecision, ApprovalRequest, BudgetReport, CallInfo
from lumora.sdk.contracts import StreamDelivery
from lumora.sdk.runtime import ProgramCallOptions
from lumora.sdk.slots import CallBinding, ProgramBinding, ProgramSlot, Slot
from lumora.sdk.tools import ToolCallResult, ToolDefinition


@dataclass(frozen=True)
class RecordedEvent:
    """Single event captured by FakeEventSink or FakeProgramRuntime."""

    payload: dict[str, JsonValue]
    delivery: StreamDelivery
    event_type: str | None


class FakeEventSink:
    """In-memory EventSink test double."""

    def __init__(self) -> None:
        self.events: list[RecordedEvent] = []

    async def emit(
        self,
        event: BaseModel | Mapping[str, JsonValue],
        *,
        delivery: StreamDelivery = StreamDelivery.DURABLE,
        event_type: str | None = None,
    ) -> None:
        resolved_type: str | None
        if isinstance(event, BaseModel):
            payload: dict[str, JsonValue] = event.model_dump(mode="json")
            resolved_type = event_type or type(event).__name__
        else:
            payload = dict(event)
            resolved_type = event_type
        self.events.append(
            RecordedEvent(payload=payload, delivery=delivery, event_type=resolved_type)
        )


class FakeApprovalPort:
    """In-memory ApprovalPort test double with scripted decisions."""

    def __init__(
        self,
        *,
        default_approved: bool = True,
        decisions: list[ApprovalDecision] | None = None,
    ) -> None:
        self.default_approved = default_approved
        self._decisions = list(decisions or [])
        self.requests: list[ApprovalRequest] = []

    async def request(self, req: ApprovalRequest) -> ApprovalDecision:
        self.requests.append(req)
        if self._decisions:
            return self._decisions.pop(0)
        return ApprovalDecision(approved=self.default_approved, actor_id="test-reviewer")


class FakeSecretPort:
    """In-memory SecretPort test double."""

    def __init__(
        self,
        *,
        secrets: Mapping[tuple[UUID, str], str] | None = None,
        bearer_tokens: Mapping[UUID, str] | None = None,
    ) -> None:
        self._secrets: dict[tuple[UUID, str], str] = dict(secrets or {})
        self._bearer_tokens: dict[UUID, str] = dict(bearer_tokens or {})

    async def get_secret(self, resource_id: UUID, field: str) -> str:
        key = (resource_id, field)
        if key not in self._secrets:
            raise KeyError(f"Secret not found for resource={resource_id} field={field!r}")
        return self._secrets[key]

    async def get_bearer_token(self, connection_id: UUID) -> str:
        if connection_id not in self._bearer_tokens:
            raise KeyError(f"Bearer token not found for connection={connection_id}")
        return self._bearer_tokens[connection_id]


def _require_nonneg_int(value: object, *, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"{name} must be a non-negative integer, got {value!r}")
    return value


def _opt_nonneg_int(value: object, *, name: str) -> int | None:
    return None if value is None else _require_nonneg_int(value, name=name)


class FakeBudgetPort:
    """In-memory exact integer micro-USD BudgetPort test double."""

    def __init__(
        self,
        *,
        initial_microusd: int | None = 1_000_000,
        max_topup_microusd: int = 10_000_000,
        max_topup_tokens: int | None = None,
    ) -> None:
        self._remaining = _opt_nonneg_int(initial_microusd, name="initial_microusd")
        self._max_topup = _require_nonneg_int(max_topup_microusd, name="max_topup_microusd")
        self._max_topup_tokens = _opt_nonneg_int(max_topup_tokens, name="max_topup_tokens")
        self.topups: list[int] = []
        self.token_topups: list[int] = []
        self.reports: list[BudgetReport] = []

    async def remaining_microusd(self) -> int | None:
        return self._remaining

    async def request_topup(self, additional_microusd: int, *, additional_tokens: int = 0) -> bool:
        amount = _require_nonneg_int(additional_microusd, name="additional_microusd")
        tokens = _require_nonneg_int(additional_tokens, name="additional_tokens")
        if amount > self._max_topup or (
            self._max_topup_tokens is not None and tokens > self._max_topup_tokens
        ):
            return False
        self._max_topup -= amount
        if self._max_topup_tokens is not None:
            self._max_topup_tokens -= tokens
        self.topups.append(amount)
        if tokens > 0:
            self.token_topups.append(tokens)
        if self._remaining is not None:
            self._remaining += amount
        return True

    async def record_usage(self, report: BudgetReport) -> None:
        self.reports.append(report)
        if self._remaining is not None:
            self._remaining = max(0, self._remaining - report.cost_microusd)


class FakeTracePort:
    """In-memory TracePort test double."""

    def __init__(self) -> None:
        self.spans: list[tuple[str, dict[str, JsonValue]]] = []
        self.annotations: list[tuple[str, JsonValue]] = []

    @asynccontextmanager
    async def span(
        self,
        name: str,
        *,
        attributes: Mapping[str, JsonValue] | None = None,
    ):
        self.spans.append((name, dict(attributes or {})))
        yield

    def annotate(self, key: str, value: JsonValue) -> None:
        self.annotations.append((key, value))


class FakeCancelPort:
    """In-memory CancelPort test double."""

    def __init__(self) -> None:
        self._event = asyncio.Event()

    def trigger(self) -> None:
        self._event.set()

    def is_cancelled(self) -> bool:
        return self._event.is_set()

    def check_cancelled(self) -> None:
        if self._event.is_set():
            raise asyncio.CancelledError("Operation cancelled")

    async def wait_cancelled(self) -> None:
        await self._event.wait()


class FakeOperationContext:
    """In-memory OperationContext test double assembling all inward ports."""

    def __init__(
        self,
        *,
        call: CallInfo | None = None,
        events: FakeEventSink | None = None,
        approvals: FakeApprovalPort | None = None,
        secrets: FakeSecretPort | None = None,
        budget: FakeBudgetPort | None = None,
        trace: FakeTracePort | None = None,
        cancel: FakeCancelPort | None = None,
    ) -> None:
        self._call = call or CallInfo(
            root_execution_id="exec-root-1",
            execution_id="exec-1",
            call_key="call-1",
            attempt=1,
        )
        self._events = events or FakeEventSink()
        self._approvals = approvals or FakeApprovalPort()
        self._secrets = secrets or FakeSecretPort()
        self._budget = budget or FakeBudgetPort()
        self._trace = trace or FakeTracePort()
        self._cancel = cancel or FakeCancelPort()

    @property
    def call(self) -> CallInfo:
        return self._call

    @property
    def events(self) -> FakeEventSink:
        return self._events

    @property
    def approvals(self) -> FakeApprovalPort:
        return self._approvals

    @property
    def secrets(self) -> FakeSecretPort:
        return self._secrets

    @property
    def budget(self) -> FakeBudgetPort:
        return self._budget

    @property
    def trace(self) -> FakeTracePort:
        return self._trace

    @property
    def cancel(self) -> FakeCancelPort:
        return self._cancel


@dataclass(frozen=True)
class RecordedInvocation:
    """Single invoke() or start_child() call captured by FakeProgramRuntime."""

    binding: CallBinding
    input_payload: dict[str, JsonValue]
    options: ProgramCallOptions | None
    is_child: bool = False


class _FakeChildHandle:
    def __init__(self, execution_id: str, value: Any) -> None:
        self._execution_id = execution_id
        self._value = value
        self.cancelled = False
        self.cancel_reason = ""

    @property
    def execution_id(self) -> str:
        return self._execution_id

    async def result(self) -> Any:
        if self.cancelled:
            raise asyncio.CancelledError(self.cancel_reason or "Child cancelled")
        return self._value

    async def cancel(self, *, reason: str = "") -> None:
        self.cancelled = True
        self.cancel_reason = reason


type SlotHandler = Callable[
    [CallBinding, dict[str, JsonValue], ProgramCallOptions | None], Awaitable[Any]
]


class FakeProgramRuntime:
    """In-memory deterministic ProgramRuntime double for coordinator tests."""

    def __init__(
        self,
        *,
        execution_id: str = "prog-exec-1",
        root_execution_id: str = "prog-exec-1",
        initial_epoch_ms: int = 1_700_000_000_000,
        handler: SlotHandler | None = None,
    ) -> None:
        self._execution_id = execution_id
        self._root_execution_id = root_execution_id
        self._now_ms = initial_epoch_ms
        self._handler = handler
        self._blobs: dict[str, bytes] = {}
        self._blob_counter = 0
        self._child_counter = 0
        self.invocations: list[RecordedInvocation] = []
        self.events: list[RecordedEvent] = []
        self.sleeps: list[float] = []

    @property
    def execution_id(self) -> str:
        return self._execution_id

    @property
    def root_execution_id(self) -> str:
        return self._root_execution_id

    def now_epoch_ms(self) -> int:
        return self._now_ms

    def advance_ms(self, delta_ms: int) -> None:
        if delta_ms < 0:
            raise ValueError("Cannot move deterministic clock backwards")
        self._now_ms += delta_ms

    @staticmethod
    def _unwrap_binding(slot: Slot | CallBinding) -> CallBinding:
        return slot.binding if isinstance(slot, Slot) else slot

    @staticmethod
    def _to_payload(input_data: BaseModel | Mapping[str, JsonValue]) -> dict[str, JsonValue]:
        if isinstance(input_data, BaseModel):
            return input_data.model_dump(mode="json")
        return dict(input_data)

    async def invoke(
        self,
        slot: Slot | CallBinding,
        input_data: BaseModel | Mapping[str, JsonValue],
        *,
        options: ProgramCallOptions | None = None,
    ) -> Any:
        binding = self._unwrap_binding(slot)
        payload = self._to_payload(input_data)
        self.invocations.append(
            RecordedInvocation(binding=binding, input_payload=payload, options=options)
        )
        if self._handler is None:
            raise RuntimeError("FakeProgramRuntime requires a handler to serve invoke()")
        return await self._handler(binding, payload, options)

    async def start_child(
        self,
        slot: ProgramSlot | ProgramBinding,
        input_data: BaseModel | Mapping[str, JsonValue],
        *,
        options: ProgramCallOptions | None = None,
    ) -> _FakeChildHandle:
        binding = slot.binding if isinstance(slot, Slot) else slot
        if not isinstance(binding, ProgramBinding):
            raise TypeError("start_child requires a ProgramSlot or ProgramBinding")
        payload = self._to_payload(input_data)
        self.invocations.append(
            RecordedInvocation(
                binding=binding, input_payload=payload, options=options, is_child=True
            )
        )
        if self._handler is None:
            raise RuntimeError("FakeProgramRuntime requires a handler to serve start_child()")
        value = await self._handler(binding, payload, options)
        self._child_counter += 1
        return _FakeChildHandle(f"{self._execution_id}:child:{self._child_counter}", value)

    async def emit_event(
        self,
        event: BaseModel | Mapping[str, JsonValue],
        *,
        delivery: StreamDelivery = StreamDelivery.DURABLE,
        event_type: str | None = None,
    ) -> None:
        resolved_type: str | None
        if isinstance(event, BaseModel):
            payload: dict[str, JsonValue] = event.model_dump(mode="json")
            resolved_type = event_type or type(event).__name__
        else:
            payload = dict(event)
            resolved_type = event_type
        self.events.append(
            RecordedEvent(payload=payload, delivery=delivery, event_type=resolved_type)
        )

    async def sleep(self, seconds: float) -> None:
        if seconds < 0:
            raise ValueError("sleep seconds must be non-negative")
        self.sleeps.append(seconds)
        self._now_ms += int(seconds * 1000)

    async def store_blob(
        self,
        payload: bytes,
        *,
        media_type: str = "application/json",
    ) -> str:
        self._blob_counter += 1
        ref = f"blob://mem/{self._blob_counter}"
        self._blobs[ref] = payload
        return ref

    async def load_blob(self, ref: str) -> bytes:
        if ref not in self._blobs:
            raise KeyError(f"Unknown blob ref {ref!r}")
        return self._blobs[ref]


@dataclass
class FakeToolSource:
    """In-memory ToolSource test double."""

    tools: tuple[ToolDefinition, ...] = ()
    handler: Callable[[str, Mapping[str, JsonValue]], Awaitable[ToolCallResult]] | None = None
    calls: list[tuple[str, dict[str, JsonValue]]] = field(default_factory=list)

    async def list_tools(self) -> tuple[ToolDefinition, ...]:
        return self.tools

    async def call_tool(
        self,
        name: str,
        arguments: Mapping[str, JsonValue],
    ) -> ToolCallResult:
        self.calls.append((name, dict(arguments)))
        if self.handler is not None:
            return await self.handler(name, arguments)
        return ToolCallResult(output={"tool": name, "arguments": dict(arguments)})


class FakeHttpAuth:
    """In-memory HttpAuth test double."""

    def __init__(self, static_headers: Mapping[str, str]) -> None:
        self._headers = dict(static_headers)

    async def headers(self, *, method: str = "GET", url: str = "") -> Mapping[str, str]:
        return dict(self._headers)


class FakeBearerAuth(FakeHttpAuth):
    """In-memory BearerAuth test double."""

    def __init__(self, token: str) -> None:
        self._token = token
        super().__init__({"Authorization": f"Bearer {token}"})

    async def bearer_token(self) -> str:
        return self._token
