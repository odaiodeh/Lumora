"""Core composition coordinators lumora.{map,repeat,choose,wait}@1 on ProgramRuntime (K-05)."""

import asyncio
from collections.abc import Mapping

from pydantic import BaseModel, ConfigDict, Field, JsonValue

from lumora.programs.call_support import gather_cancel_on_error
from lumora.programs.errors import ProgramExecutionError
from lumora.programs.graph.coordinator import GraphContract, GraphCoordinator
from lumora.sdk import (
    Contract,
    Plugin,
    ProgramCallOptions,
    ProgramRuntime,
    Slot,
    StreamDelivery,
    contract,
    coordinator_type,
)


class AnyJsonInput(BaseModel):
    model_config = ConfigDict(extra="allow")


class AnyJsonOutput(BaseModel):
    model_config = ConfigDict(extra="allow")


@contract("lumora.json@1", family="program", title="Generic JSON Program Contract")
class AnyJsonContract(Contract[AnyJsonInput, AnyJsonOutput]):
    """Open JSON wire contract used by core composition coordinators."""


class MapConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    body: Slot[AnyJsonContract]
    items_field: str = Field(default="items", min_length=1)
    max_concurrency: int | None = Field(default=None, ge=1, le=128)


@coordinator_type(
    "lumora.map@1",
    implements=AnyJsonContract,
    config=MapConfig,
    tags=("core", "composition", "parallel"),
    title="Parallel Map",
)
class MapCoordinator:
    """Fan out over a list in parallel and aggregate results in deterministic index order."""

    @staticmethod
    async def run(
        runtime: ProgramRuntime,
        cfg: MapConfig,
        input_data: Mapping[str, JsonValue] | BaseModel,
    ) -> dict[str, JsonValue]:
        raw = (
            input_data.model_dump(mode="json")
            if isinstance(input_data, BaseModel)
            else dict(input_data)
        )
        items = raw.get(cfg.items_field)
        if not isinstance(items, list):
            raise ProgramExecutionError(
                f"lumora.map@1 input field {cfg.items_field!r} must be a list"
            )

        sem = asyncio.Semaphore(cfg.max_concurrency) if cfg.max_concurrency is not None else None

        async def _run_item(idx: int, item: JsonValue) -> JsonValue:
            payload = item if isinstance(item, Mapping) else {"item": item, "index": idx}
            opts = ProgramCallOptions(call_key=f"item#{idx}", occurrence_key=f"item#{idx}")
            if sem is None:
                return await runtime.invoke(cfg.body, payload, options=opts)
            async with sem:
                return await runtime.invoke(cfg.body, payload, options=opts)

        results = await gather_cancel_on_error([_run_item(i, item) for i, item in enumerate(items)])
        return {"results": list(results), "count": len(results)}


class RepeatConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    body: Slot[AnyJsonContract]
    max_iterations: int = Field(default=5, ge=1, le=100)
    stop_field: str | None = None
    stop_equals: JsonValue = True


@coordinator_type(
    "lumora.repeat@1",
    implements=AnyJsonContract,
    config=RepeatConfig,
    tags=("core", "composition", "loop"),
    title="Bounded Repeat",
)
class RepeatCoordinator:
    """Run a Slot iteratively up to max_iterations with local deterministic stop check."""

    @staticmethod
    async def run(
        runtime: ProgramRuntime,
        cfg: RepeatConfig,
        input_data: Mapping[str, JsonValue] | BaseModel,
    ) -> dict[str, JsonValue]:
        current: JsonValue = (
            input_data.model_dump(mode="json")
            if isinstance(input_data, BaseModel)
            else dict(input_data)
        )
        history: list[JsonValue] = []
        for idx in range(1, cfg.max_iterations + 1):
            opts = ProgramCallOptions(call_key=f"iter#{idx}", occurrence_key=f"iter#{idx}")
            payload = (
                {**current, "iteration": idx}
                if isinstance(current, Mapping)
                else {"value": current, "iteration": idx}
            )
            current = await runtime.invoke(cfg.body, payload, options=opts)
            history.append(current)
            if (
                cfg.stop_field is not None
                and isinstance(current, Mapping)
                and current.get(cfg.stop_field) == cfg.stop_equals
            ):
                return {
                    "result": current,
                    "iterations": idx,
                    "stopped_early": True,
                    "history": history,
                }
        return {
            "result": current,
            "iterations": len(history),
            "stopped_early": False,
            "history": history,
        }


class ChooseConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    selector_field: str = Field(default="route", min_length=1)
    branches: dict[str, Slot[AnyJsonContract]] = Field(min_length=1)
    default_branch: str | None = None


@coordinator_type(
    "lumora.choose@1",
    implements=AnyJsonContract,
    config=ChooseConfig,
    tags=("core", "composition", "branch"),
    title="Local Branch Selector",
)
class ChooseCoordinator:
    """Select one named branch locally (zero worker calls) and invoke its bound Slot."""

    @staticmethod
    async def run(
        runtime: ProgramRuntime,
        cfg: ChooseConfig,
        input_data: Mapping[str, JsonValue] | BaseModel,
    ) -> dict[str, JsonValue]:
        raw = (
            input_data.model_dump(mode="json")
            if isinstance(input_data, BaseModel)
            else dict(input_data)
        )
        key = str(raw.get(cfg.selector_field, ""))
        chosen = key if key in cfg.branches else cfg.default_branch
        if chosen is None or chosen not in cfg.branches:
            raise ProgramExecutionError(
                f"lumora.choose@1 selector {key!r} matched no branch in {sorted(cfg.branches)!r}"
            )
        opts = ProgramCallOptions(
            call_key=f"branch:{chosen}#1", occurrence_key=f"branch:{chosen}#1"
        )
        out = await runtime.invoke(cfg.branches[chosen], raw, options=opts)
        return {"branch": chosen, "result": out}


class WaitConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    delay_seconds: float = Field(default=0.0, ge=0.0, le=2_592_000.0)
    next_slot: Slot[AnyJsonContract] | None = None


@coordinator_type(
    "lumora.wait@1",
    implements=AnyJsonContract,
    config=WaitConfig,
    tags=("core", "composition", "timer"),
    title="Durable Wait",
)
class WaitCoordinator:
    """Sleep durably via ProgramRuntime.sleep() and optionally continue into next_slot."""

    @staticmethod
    async def run(
        runtime: ProgramRuntime,
        cfg: WaitConfig,
        input_data: Mapping[str, JsonValue] | BaseModel,
    ) -> dict[str, JsonValue]:
        raw = (
            input_data.model_dump(mode="json")
            if isinstance(input_data, BaseModel)
            else dict(input_data)
        )
        if cfg.delay_seconds > 0:
            await runtime.sleep(cfg.delay_seconds)
        await runtime.emit_event(
            {"delay_seconds": cfg.delay_seconds, "waited": True},
            delivery=StreamDelivery.DURABLE,
            event_type="wait.resumed",
        )
        if cfg.next_slot is not None:
            opts = ProgramCallOptions(call_key="after_wait#1", occurrence_key="after_wait#1")
            out = await runtime.invoke(cfg.next_slot, raw, options=opts)
            return {"waited_seconds": cfg.delay_seconds, "result": out}
        return {"waited_seconds": cfg.delay_seconds, "input": raw}


CORE_PROGRAMS_PLUGIN = Plugin(
    key="lumora.programs",
    version="1.0.0",
    contracts=(GraphContract, AnyJsonContract),
    coordinators=(
        GraphCoordinator,
        MapCoordinator,
        RepeatCoordinator,
        ChooseCoordinator,
        WaitCoordinator,
    ),
)
