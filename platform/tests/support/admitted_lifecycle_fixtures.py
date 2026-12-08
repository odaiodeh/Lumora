"""Reusable coordinator plugins and stubs for unified admitted-runtime integration tests."""

from collections.abc import Mapping
from typing import Any

from pydantic import BaseModel, ConfigDict, JsonValue

from lumora.bootstrap.catalog import build_v4_catalog
from lumora.programs.graph.coordinator import GraphContract
from lumora.sdk import (
    Contract,
    Plugin,
    ProgramCallOptions,
    ProgramRuntime,
    Slot,
    contract,
    coordinator_type,
)
from plugins.artifacts.plugin import StoreArtifactContract


class DualSlotConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    first: Slot[StoreArtifactContract]
    second: Slot[StoreArtifactContract]


class DualSlotInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str
    content_base64: str


class DualSlotOutput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    first_sha: str
    second_sha: str


@contract("test.dual_slot_contract@1", family="testing")
class DualSlotContract(Contract[DualSlotInput, DualSlotOutput]):
    """Two-slot contract proving non-graph Python coordinator config resolution."""


@coordinator_type("test.dual_slot@1", implements=DualSlotContract, config=DualSlotConfig)
class DualSlotCoordinator:
    @staticmethod
    async def run(
        runtime: ProgramRuntime,
        cfg: DualSlotConfig,
        input_data: Mapping[str, JsonValue] | DualSlotInput,
    ) -> DualSlotOutput:
        inp = (
            input_data
            if isinstance(input_data, DualSlotInput)
            else DualSlotInput.model_validate(input_data)
        )
        r1 = await runtime.invoke(
            cfg.first,
            {"name": f"a-{inp.name}", "content_base64": inp.content_base64},
            options=ProgramCallOptions(call_key="first#1", occurrence_key="first#1"),
        )
        r2 = await runtime.invoke(
            cfg.second,
            {"name": f"b-{inp.name}", "content_base64": inp.content_base64},
            options=ProgramCallOptions(call_key="second#1", occurrence_key="second#1"),
        )
        assert isinstance(r1, dict) and isinstance(r2, dict)
        return DualSlotOutput(first_sha=str(r1["sha256"]), second_sha=str(r2["sha256"]))


class CappedChildConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    child: Slot[GraphContract]
    cap_microusd: int = 0


@coordinator_type("test.capped_child@1", implements=DualSlotContract, config=CappedChildConfig)
class CappedChildCoordinator:
    @staticmethod
    async def run(
        runtime: ProgramRuntime,
        cfg: CappedChildConfig,
        input_data: Mapping[str, JsonValue] | DualSlotInput,
    ) -> DualSlotOutput:
        inp = (
            input_data
            if isinstance(input_data, DualSlotInput)
            else DualSlotInput.model_validate(input_data)
        )
        res = await runtime.invoke(
            cfg.child,
            {"name": inp.name, "content_base64": inp.content_base64},
            options=ProgramCallOptions(
                call_key="capped#1",
                occurrence_key="capped#1",
                budget_cap_microusd=cfg.cap_microusd,
            ),
        )
        assert isinstance(res, dict)
        sha = str(res.get("sha256") or (res.get("output") or {}).get("sha") or "")
        return DualSlotOutput(first_sha=sha, second_sha=sha)


DUAL_SLOT_PLUGIN = Plugin(
    key="test.dual_slot_plugin",
    version="1.0.0",
    contracts=(DualSlotContract,),
    coordinators=(DualSlotCoordinator, CappedChildCoordinator),
)


def build_catalog_with_dual_slot():
    """Return validated default v4 catalog plus DUAL_SLOT_PLUGIN for Python coordinator tests."""
    cat = build_v4_catalog()
    cat.register_plugin(DUAL_SLOT_PLUGIN)
    cat.validate()
    return cat


class RecordingProgramLauncher:
    """Minimal AdmittedProgramLauncher stub proving launcher routing precedes local token ports."""

    def __init__(self) -> None:
        self.launched_execution_ids: list[str] = []

    async def should_launch(self, record: Any, manifest: Any) -> bool:
        del manifest
        return bool(record.remote_execution)

    async def launch(
        self, record: Any, *, manifest: Any, revision: Any, input_data: Any, wait: bool = True
    ) -> Any:
        del manifest, revision, input_data, wait
        self.launched_execution_ids.append(record.execution_id)
        return {"launched": record.execution_id}

    async def count_occurrences(self, record: Any) -> int:
        del record
        return 1
