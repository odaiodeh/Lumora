"""Pure lumora.sdk conformance testing Operations & Python Coordinator (4-pairing & replay)."""

from collections.abc import Mapping
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, JsonValue

from lumora.sdk import (
    Contract,
    ContractAdapter,
    Effects,
    Mediation,
    OperationContext,
    Plugin,
    ProgramCallOptions,
    ProgramRuntime,
    ProgramSlot,
    Slot,
    contract,
    coordinator_type,
    operation_type,
)


class TestingPayload(BaseModel):
    model_config = ConfigDict(extra="allow")


@contract("testing.json@1", family="testing", title="Testing JSON Contract")
class TestingJsonContract(Contract[TestingPayload, TestingPayload]):
    """Generic JSON contract for v4 Program/Operation conformance tests."""


class EchoOpConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    tag: str = "echo"
    append_value: JsonValue = None


@operation_type(
    "testing.echo@1",
    implements=TestingJsonContract,
    config=EchoOpConfig,
    effects=Effects.PURE,
    mediation=Mediation.FULL,
    tags=("testing",),
    title="Testing Echo",
)
class TestingEchoOperation:
    @staticmethod
    async def execute(
        input_data: TestingPayload,
        cfg: EchoOpConfig,
        deps: Mapping[str, Any],
        ctx: OperationContext,
    ) -> dict[str, JsonValue]:
        _ = (deps, ctx)
        raw = input_data.model_dump(mode="json")
        out: dict[str, JsonValue] = {**raw, "tag": cfg.tag}
        if cfg.append_value is not None:
            out["appended"] = cfg.append_value
        return out


class IncrementOpConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    step: int = Field(default=1, ge=1)
    stop_at: int | None = None


@operation_type(
    "testing.increment@1",
    implements=TestingJsonContract,
    config=IncrementOpConfig,
    effects=Effects.PURE,
    mediation=Mediation.FULL,
    tags=("testing",),
    title="Testing Increment",
)
class TestingIncrementOperation:
    @staticmethod
    async def execute(
        input_data: TestingPayload,
        cfg: IncrementOpConfig,
        deps: Mapping[str, Any],
        ctx: OperationContext,
    ) -> dict[str, JsonValue]:
        _ = (deps, ctx)
        raw = input_data.model_dump(mode="json")
        current = int(raw.get("count") or 0)
        nxt = current + cfg.step
        done = cfg.stop_at is not None and nxt >= cfg.stop_at
        return {"count": nxt, "done": done}


class PipelineCoordinatorConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    first: Slot[TestingJsonContract]
    second: Slot[TestingJsonContract] | None = None
    child_program: ProgramSlot[TestingJsonContract] | None = None


@coordinator_type(
    "testing.pipeline@1",
    implements=TestingJsonContract,
    config=PipelineCoordinatorConfig,
    tags=("testing", "python"),
    title="Testing Python Pipeline Coordinator",
)
class TestingPipelineCoordinator:
    """Installed Python coordinator composing Slot and ProgramSlot on ProgramRuntime."""

    @staticmethod
    async def run(
        runtime: ProgramRuntime,
        cfg: PipelineCoordinatorConfig,
        input_data: Mapping[str, JsonValue] | BaseModel,
    ) -> dict[str, JsonValue]:
        raw = (
            input_data.model_dump(mode="json")
            if isinstance(input_data, BaseModel)
            else dict(input_data)
        )
        first_out = await runtime.invoke(
            cfg.first,
            raw,
            options=ProgramCallOptions(call_key="first#1", occurrence_key="first#1"),
        )
        second_out: JsonValue = first_out
        if cfg.second is not None:
            payload = dict(first_out) if isinstance(first_out, Mapping) else {"value": first_out}
            second_out = await runtime.invoke(
                cfg.second,
                payload,
                options=ProgramCallOptions(call_key="second#1", occurrence_key="second#1"),
            )
        child_out: JsonValue = None
        if cfg.child_program is not None:
            payload = dict(second_out) if isinstance(second_out, Mapping) else {"value": second_out}
            handle = await runtime.start_child(
                cfg.child_program,
                payload,
                options=ProgramCallOptions(call_key="child#1", occurrence_key="child#1"),
            )
            child_out = await handle.result()
        return {"first": first_out, "second": second_out, "child": child_out}


PLUGIN = Plugin(
    key="testing",
    version="1.0.0",
    contracts=(TestingJsonContract,),
    adapters=(
        ContractAdapter(
            key="testing.adapt_graph@1",
            source_contract="lumora.graph_io@1",
            target_contract="testing.json@1",
        ),
        ContractAdapter(
            key="testing.adapt_any_json@1",
            source_contract="lumora.json@1",
            target_contract="testing.json@1",
        ),
    ),
    operations=(TestingEchoOperation, TestingIncrementOperation),
    coordinators=(TestingPipelineCoordinator,),
)
