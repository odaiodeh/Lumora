"""Unified deterministic ProgramRuntime port shared by visual and Python Programs (K-05)."""

from collections.abc import Mapping
from typing import Any, Protocol, TypeVar, runtime_checkable

from pydantic import BaseModel, Field, JsonValue, model_validator

from lumora.sdk.contracts import StreamDelivery
from lumora.sdk.environments import validate_environment_name
from lumora.sdk.keys import NonNegStrictInt, SdkModel
from lumora.sdk.slots import CallBinding, ProgramBinding, ProgramSlot, Slot

O_co = TypeVar("O_co", covariant=True)


class ProgramCallOptions(SdkModel):
    """Per-call durable coordination options supplied to ProgramRuntime."""

    call_key: str | None = None
    occurrence_key: str | None = None
    timeout_seconds: float | None = Field(default=None, gt=0)
    budget_cap_microusd: NonNegStrictInt | None = None
    environment: str | None = None

    @model_validator(mode="after")
    def _validate_environment(self) -> ProgramCallOptions:
        if self.environment is not None:
            validate_environment_name(self.environment)
        return self


@runtime_checkable
class ChildExecutionHandle(Protocol[O_co]):
    """Durable handle to a child Program started through ProgramSlot[C] (K-07)."""

    @property
    def execution_id(self) -> str: ...

    async def result(self) -> O_co: ...

    async def cancel(self, *, reason: str = "") -> None: ...


@runtime_checkable
class ProgramRuntime(Protocol):
    """Unified deterministic runtime port for lumora.graph@1 and Python coordinators (K-05)."""

    @property
    def execution_id(self) -> str: ...

    @property
    def root_execution_id(self) -> str: ...

    def now_epoch_ms(self) -> int: ...

    async def invoke(
        self,
        slot: Slot | CallBinding,
        input_data: BaseModel | Mapping[str, JsonValue],
        *,
        options: ProgramCallOptions | None = None,
    ) -> Any: ...

    async def start_child(
        self,
        slot: ProgramSlot | ProgramBinding,
        input_data: BaseModel | Mapping[str, JsonValue],
        *,
        options: ProgramCallOptions | None = None,
    ) -> ChildExecutionHandle[Any]: ...

    async def emit_event(
        self,
        event: BaseModel | Mapping[str, JsonValue],
        *,
        delivery: StreamDelivery = StreamDelivery.DURABLE,
        event_type: str | None = None,
    ) -> None: ...

    async def sleep(self, seconds: float) -> None: ...

    async def store_blob(
        self,
        payload: bytes,
        *,
        media_type: str = "application/json",
    ) -> str: ...

    async def load_blob(self, ref: str) -> bytes: ...
