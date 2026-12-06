"""Abstract OperationContext and inward runtime ports (K-09)."""

from collections.abc import Mapping
from contextlib import AbstractAsyncContextManager
from typing import Protocol, runtime_checkable
from uuid import UUID

from pydantic import BaseModel, Field, JsonValue

from lumora.sdk.contracts import StreamDelivery
from lumora.sdk.keys import NonNegStrictInt, SdkModel


class CallInfo(SdkModel):
    """Attempt identity and authoritative deadline metadata for an Operation execution."""

    root_execution_id: str
    execution_id: str
    call_key: str
    attempt: int = Field(default=1, ge=1)
    deadline_epoch_ms: int | None = None
    occurrence_key: str | None = None


class ApprovalRequest(SdkModel):
    """Mediated in-flight tool/action approval request issued by Mediation.FULL operations."""

    action: str
    summary: str
    arguments: dict[str, JsonValue] = Field(default_factory=dict)
    idempotency_key: str | None = None


class ApprovalDecision(SdkModel):
    """Outcome of a mediated in-flight approval or durable human review decision."""

    approved: bool
    reason: str = ""
    actor_id: str | None = None
    decision_id: str | None = None
    response: JsonValue = None
    expires_at_epoch_ms: int | None = None
    superseded: bool = False
    subject_digest: str | None = None


class BudgetReport(SdkModel):
    """Exact integer micro-USD and token usage recorded by an Operation (B-01)."""

    cost_microusd: NonNegStrictInt
    input_tokens: NonNegStrictInt = 0
    output_tokens: NonNegStrictInt = 0
    provider: str | None = None
    model: str | None = None


@runtime_checkable
class EventSink(Protocol):
    """Inward port emitting typed live stream events (DELTA | LATEST | DURABLE)."""

    async def emit(
        self,
        event: BaseModel | Mapping[str, JsonValue],
        *,
        delivery: StreamDelivery = StreamDelivery.DURABLE,
        event_type: str | None = None,
    ) -> None: ...


@runtime_checkable
class ApprovalPort(Protocol):
    """Inward port for mediated in-flight approvals (served via AttemptGateway remotely)."""

    async def request(self, req: ApprovalRequest) -> ApprovalDecision: ...


@runtime_checkable
class SecretPort(Protocol):
    """Inward port redeeming scoped static secrets or JIT OAuth access tokens (S-05)."""

    async def get_secret(self, resource_id: UUID, field: str) -> str: ...

    async def get_bearer_token(self, connection_id: UUID) -> str: ...


@runtime_checkable
class BudgetPort(Protocol):
    """Inward port for exact micro-USD budget top-ups and usage reporting (B-03)."""

    async def remaining_microusd(self) -> int | None: ...

    async def request_topup(
        self, additional_microusd: int, *, additional_tokens: int = 0
    ) -> bool: ...

    async def record_usage(self, report: BudgetReport) -> None: ...


@runtime_checkable
class TracePort(Protocol):
    """Inward port recording structured spans and annotations."""

    def span(
        self,
        name: str,
        *,
        attributes: Mapping[str, JsonValue] | None = None,
    ) -> AbstractAsyncContextManager[None]: ...

    def annotate(self, key: str, value: JsonValue) -> None: ...


@runtime_checkable
class CancelPort(Protocol):
    """Inward port observing cooperative attempt cancellation."""

    def is_cancelled(self) -> bool: ...

    def check_cancelled(self) -> None: ...

    async def wait_cancelled(self) -> None: ...


@runtime_checkable
class OperationContext(Protocol):
    """Pure inward context injected into every @operation_type attempt (K-09)."""

    @property
    def call(self) -> CallInfo: ...

    @property
    def events(self) -> EventSink: ...

    @property
    def approvals(self) -> ApprovalPort: ...

    @property
    def secrets(self) -> SecretPort: ...

    @property
    def budget(self) -> BudgetPort: ...

    @property
    def trace(self) -> TracePort: ...

    @property
    def cancel(self) -> CancelPort: ...
