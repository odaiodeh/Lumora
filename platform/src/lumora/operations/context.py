"""Local in-process OperationContext and inward port implementations (K-09)."""

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from contextlib import asynccontextmanager
from uuid import UUID

from pydantic import BaseModel, Field, JsonValue

from lumora.operations.taint import TaintRedactor
from lumora.sdk import (
    ApprovalDecision,
    ApprovalRequest,
    BudgetPort,
    BudgetReport,
    CallInfo,
    SdkModel,
    StreamDelivery,
)

type ApprovalHandler = Callable[[ApprovalRequest], Awaitable[ApprovalDecision]]
type SecretResolver = Callable[[UUID, str], Awaitable[str]]
type BearerTokenResolver = Callable[[UUID], Awaitable[str]]


def _require_nonneg_int(value: object, *, label: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"{label} must be an exact non-negative integer (B-01)")
    return value


class RecordedEvent(SdkModel):
    """Stream event captured by LocalEventSink after taint redaction."""

    sequence: int = Field(ge=1)
    event_type: str
    delivery: StreamDelivery
    payload: dict[str, JsonValue] = Field(default_factory=dict)


class LocalEventSink:
    """Inward EventSink port recording DELTA | LATEST | DURABLE events safely."""

    def __init__(
        self,
        redactor: TaintRedactor,
        *,
        on_event: Callable[[RecordedEvent], None] | None = None,
    ) -> None:
        self._redactor = redactor
        self._on_event = on_event
        self._events: list[RecordedEvent] = []
        self._latest_by_type: dict[str, RecordedEvent] = {}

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
        rec = RecordedEvent(
            sequence=len(self._events) + 1,
            event_type=clean_type,
            delivery=delivery,
            payload=payload_dict,
        )
        self._events.append(rec)
        if delivery is StreamDelivery.LATEST:
            self._latest_by_type[clean_type] = rec
        if self._on_event is not None:
            self._on_event(rec)

    @property
    def recorded(self) -> tuple[RecordedEvent, ...]:
        return tuple(self._events)

    @property
    def latest(self) -> Mapping[str, RecordedEvent]:
        return dict(self._latest_by_type)


class LocalApprovalPort:
    """Inward ApprovalPort for Mediation.FULL in-flight approvals (fail-closed + taint-scrubbed)."""

    def __init__(
        self,
        handler: ApprovalHandler | None = None,
        *,
        redactor: TaintRedactor | None = None,
    ) -> None:
        self._handler = handler
        self._redactor = redactor
        self._requests: list[ApprovalRequest] = []

    def _scrub_request(self, req: ApprovalRequest) -> ApprovalRequest:
        if self._redactor is None:
            return req
        clean_args = self._redactor.redact_json(req.arguments)
        return req.model_copy(
            update={
                "action": self._redactor.redact_text(req.action),
                "summary": self._redactor.redact_text(req.summary),
                "arguments": clean_args if isinstance(clean_args, dict) else {},
                "idempotency_key": (
                    self._redactor.redact_text(req.idempotency_key)
                    if req.idempotency_key is not None
                    else None
                ),
            }
        )

    async def request(self, req: ApprovalRequest) -> ApprovalDecision:
        scrubbed = self._scrub_request(req)
        self._requests.append(scrubbed)
        if self._handler is None:
            return ApprovalDecision(
                approved=False,
                reason="No approval handler configured (fail-closed)",
            )
        return await self._handler(scrubbed)

    @property
    def requests(self) -> tuple[ApprovalRequest, ...]:
        return tuple(self._requests)


class LocalSecretPort:
    """Inward SecretPort redeeming scoped secrets and registering them in TaintRedactor."""

    def __init__(
        self,
        redactor: TaintRedactor,
        *,
        secret_resolver: SecretResolver | None = None,
        bearer_resolver: BearerTokenResolver | None = None,
    ) -> None:
        self._redactor = redactor
        self._secret_resolver = secret_resolver
        self._bearer_resolver = bearer_resolver

    async def get_secret(self, resource_id: UUID, field: str) -> str:
        if self._secret_resolver is None:
            raise PermissionError(f"Secret lookup denied for resource {resource_id}.{field}")
        value = await self._secret_resolver(resource_id, field)
        self._redactor.register(value)
        return value

    async def get_bearer_token(self, connection_id: UUID) -> str:
        if self._bearer_resolver is None:
            raise PermissionError(f"Bearer token lookup denied for connection {connection_id}")
        token = await self._bearer_resolver(connection_id)
        self._redactor.register(token)
        return token


class LocalBudgetPort:
    """Inward BudgetPort tracking exact integer micro-USD usage (B-01)."""

    def __init__(self, *, limit_microusd: int | None = None) -> None:
        self._limit = (
            _require_nonneg_int(limit_microusd, label="limit_microusd")
            if limit_microusd is not None
            else None
        )
        self._spent = 0
        self._reports: list[BudgetReport] = []

    async def remaining_microusd(self) -> int | None:
        if self._limit is None:
            return None
        return max(0, self._limit - self._spent)

    async def request_topup(
        self, additional_microusd: int, *, additional_tokens: int = 0
    ) -> bool:
        delta = _require_nonneg_int(additional_microusd, label="additional_microusd")
        _require_nonneg_int(additional_tokens, label="additional_tokens")
        if self._limit is None:
            return True
        return self._spent + delta <= self._limit

    async def record_usage(self, report: BudgetReport) -> None:
        self._reports.append(report)
        self._spent += int(report.cost_microusd)

    @property
    def spent_microusd(self) -> int:
        return self._spent

    @property
    def reports(self) -> tuple[BudgetReport, ...]:
        return tuple(self._reports)


class LocalTracePort:
    """Inward TracePort recording taint-redacted span names and annotations."""

    def __init__(self, redactor: TaintRedactor | None = None) -> None:
        self._redactor = redactor or TaintRedactor()
        self._annotations: dict[str, JsonValue] = {}
        self._spans: list[tuple[str, dict[str, JsonValue]]] = []

    @asynccontextmanager
    async def span(
        self,
        name: str,
        *,
        attributes: Mapping[str, JsonValue] | None = None,
    ) -> AsyncIterator[None]:
        clean_name = self._redactor.redact_text(name)
        clean_attrs = self._redactor.redact_json(dict(attributes or {}))
        attr_dict = clean_attrs if isinstance(clean_attrs, dict) else {}
        self._spans.append((clean_name, attr_dict))
        yield

    def annotate(self, key: str, value: JsonValue) -> None:
        clean_key = self._redactor.redact_text(key)
        self._annotations[clean_key] = self._redactor.redact_json(value)

    @property
    def annotations(self) -> Mapping[str, JsonValue]:
        return dict(self._annotations)


class LocalCancelPort:
    """Inward CancelPort providing cooperative attempt cancellation."""

    def __init__(self) -> None:
        self._event = asyncio.Event()

    def trigger(self) -> None:
        self._event.set()

    def is_cancelled(self) -> bool:
        return self._event.is_set()

    def check_cancelled(self) -> None:
        if self._event.is_set():
            raise asyncio.CancelledError("Operation attempt cancelled")

    async def wait_cancelled(self) -> None:
        await self._event.wait()


class LocalOperationContext:
    """Concrete in-process OperationContext binding all K-09 inward ports."""

    def __init__(
        self,
        call: CallInfo,
        *,
        redactor: TaintRedactor | None = None,
        approval_handler: ApprovalHandler | None = None,
        secret_resolver: SecretResolver | None = None,
        bearer_resolver: BearerTokenResolver | None = None,
        budget_limit_microusd: int | None = None,
        budget_port: BudgetPort | None = None,
        on_event: Callable[[RecordedEvent], None] | None = None,
    ) -> None:
        self._call = call
        self._redactor = redactor or TaintRedactor()
        self._events = LocalEventSink(self._redactor, on_event=on_event)
        self._approvals = LocalApprovalPort(approval_handler, redactor=self._redactor)
        self._secrets = LocalSecretPort(
            self._redactor,
            secret_resolver=secret_resolver,
            bearer_resolver=bearer_resolver,
        )
        self._budget: BudgetPort = (
            budget_port
            if budget_port is not None
            else LocalBudgetPort(limit_microusd=budget_limit_microusd)
        )
        self._trace = LocalTracePort(self._redactor)
        self._cancel = LocalCancelPort()

    @property
    def redactor(self) -> TaintRedactor:
        return self._redactor

    @property
    def call(self) -> CallInfo:
        return self._call

    @property
    def events(self) -> LocalEventSink:
        return self._events

    @property
    def approvals(self) -> LocalApprovalPort:
        return self._approvals

    @property
    def secrets(self) -> LocalSecretPort:
        return self._secrets

    @property
    def budget(self) -> BudgetPort:
        return self._budget

    @property
    def trace(self) -> LocalTracePort:
        return self._trace

    @property
    def cancel(self) -> LocalCancelPort:
        return self._cancel
