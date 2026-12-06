"""Tests for lumora.graph@1: CallStep, 3-scope state, lexical writes, ACTIVE joins, loops."""

import asyncio
from collections.abc import Mapping
from typing import Any

import pytest
from pydantic import BaseModel, ConfigDict, JsonValue
from support.testing_plugin import PLUGIN as TESTING_PLUGIN

from lumora.bootstrap.v4 import build_v4_catalog
from lumora.operations import OperationInvoker
from lumora.programs import (
    CallStep,
    ChannelReducer,
    ChannelWrite,
    GraphConfig,
    GraphEdge,
    IrreducibleLoopError,
    LocalProgramRuntime,
    MatchCase,
    MatchRoute,
    RuleClause,
    RuleRoute,
    StateChannel,
    validate_graph,
)
from lumora.resources.store import InMemoryResourceStore
from lumora.sdk import (
    ConditionOp,
    Contract,
    Effects,
    Mediation,
    OperationBinding,
    OperationContext,
    Plugin,
    contract,
    operation_type,
)

pytestmark = pytest.mark.unit


class _DelayInput(BaseModel):
    model_config = ConfigDict(extra="allow")


@contract("graph_test.delay@1")
class _DelayContract(Contract[_DelayInput, _DelayInput]):
    pass


class _DelayConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    delay_seconds: float = 0.0
    value: JsonValue = None
    large_repeat: int = 0


def _test_catalog():
    @operation_type(
        "graph_test.delay@1",
        implements=_DelayContract,
        config=_DelayConfig,
        effects=Effects.PURE,
        mediation=Mediation.FULL,
    )
    class _DelayOp:
        @staticmethod
        async def execute(
            input_data: _DelayInput,
            cfg: _DelayConfig,
            deps: Mapping[str, Any],
            ctx: OperationContext,
        ) -> dict[str, JsonValue]:
            _ = (deps, ctx)
            if cfg.delay_seconds > 0:
                await asyncio.sleep(cfg.delay_seconds)
            if cfg.large_repeat > 0:
                return {"blob": "X" * cfg.large_repeat}
            return {"value": cfg.value, **input_data.model_dump(mode="json")}

    catalog = build_v4_catalog()
    catalog.register_plugin(TESTING_PLUGIN)
    catalog.register_plugin(
        Plugin(
            key="graph_test_ops",
            version="1.0.0",
            contracts=(_DelayContract,),
            operations=(_DelayOp,),
        )
    )
    catalog.validate()
    return catalog


@pytest.mark.asyncio
async def test_graph_parallel_lexical_writes_and_all_three_reducers():
    """Parallel frontier finishes b before a, yet commits APPEND/MERGE_MAP in lexical order."""
    catalog = _test_catalog()
    invoker = OperationInvoker(catalog, InMemoryResourceStore())
    rt = LocalProgramRuntime(catalog, invoker, owner_id="alice")

    cfg = GraphConfig(
        entry_steps=("step_b", "step_a"),
        channels=(
            StateChannel(name="log", reducer=ChannelReducer.APPEND),
            StateChannel(name="merged", reducer=ChannelReducer.MERGE_MAP),
            StateChannel(name="last", reducer=ChannelReducer.SINGLE),
        ),
        steps=(
            CallStep(
                uid="step_a",
                binding=OperationBinding(
                    operation_key="graph_test.delay@1",
                    config={"delay_seconds": 0.05, "value": "A"},
                ),
                channel_writes=(
                    ChannelWrite(channel="log", source_expr="results.step_a.value"),
                    ChannelWrite(channel="merged", source_expr='$literal:{"k": "from_a", "a": 1}'),
                    ChannelWrite(channel="last", source_expr="results.step_a.value"),
                ),
            ),
            CallStep(
                uid="step_b",
                binding=OperationBinding(
                    operation_key="graph_test.delay@1",
                    config={"delay_seconds": 0.0, "value": "B"},
                ),
                channel_writes=(
                    ChannelWrite(channel="log", source_expr="results.step_b.value"),
                    ChannelWrite(channel="merged", source_expr='$literal:{"k": "from_b", "b": 2}'),
                    ChannelWrite(channel="last", source_expr="results.step_b.value"),
                ),
            ),
        ),
        output_mapping={"log": "values.log", "merged": "values.merged", "last": "values.last"},
    )
    out = await rt.execute_coordinator("lumora.graph@1", cfg.model_dump(mode="json"), {})
    assert out["output"]["log"] == ["A", "B"]
    assert out["output"]["merged"] == {"k": "from_b", "a": 1, "b": 2}
    assert out["output"]["last"] == "B"
    assert out["executed_occurrences"] == ["step_a#1", "step_b#1"]


@pytest.mark.asyncio
async def test_graph_local_match_route_active_join_and_zero_worker_routing():
    """MatchRoute/RuleRoute run locally with zero worker calls; JoinPolicy.ACTIVE rejoins."""
    catalog = _test_catalog()
    invoker = OperationInvoker(catalog, InMemoryResourceStore())
    rt = LocalProgramRuntime(catalog, invoker, owner_id="alice")

    cfg = GraphConfig(
        entry_steps=("start",),
        channels=(StateChannel(name="picked", reducer=ChannelReducer.SINGLE),),
        steps=(
            CallStep(
                uid="start",
                binding=OperationBinding(operation_key="testing.echo@1", config={"tag": "start"}),
                input_mapping={"branch": "input.branch"},
            ),
            CallStep(
                uid="yes_branch",
                binding=OperationBinding(operation_key="testing.echo@1", config={"tag": "yes"}),
                channel_writes=(
                    ChannelWrite(channel="picked", source_expr="results.yes_branch.tag"),
                ),
            ),
            CallStep(
                uid="no_branch",
                binding=OperationBinding(operation_key="testing.echo@1", config={"tag": "no"}),
                channel_writes=(
                    ChannelWrite(channel="picked", source_expr="results.no_branch.tag"),
                ),
            ),
            CallStep(
                uid="finish",
                binding=OperationBinding(operation_key="testing.echo@1", config={"tag": "done"}),
                input_mapping={"chosen": "values.picked"},
            ),
        ),
        routes={
            "start": MatchRoute(
                source_expr="results.start.branch",
                cases=(
                    MatchCase(equals="yes", targets=("yes_branch",)),
                    MatchCase(equals="no", targets=("no_branch",)),
                ),
                default_end=True,
            )
        },
        edges=(
            GraphEdge(source="yes_branch", target="finish"),
            GraphEdge(source="no_branch", target="finish"),
        ),
        output_mapping={"chosen": "results.finish.chosen", "tag": "results.finish.tag"},
    )
    out = await rt.execute_coordinator(
        "lumora.graph@1", cfg.model_dump(mode="json"), {"branch": "yes"}
    )
    assert out["output"] == {"chosen": "yes", "tag": "done"}
    assert out["executed_occurrences"] == ["start#1", "yes_branch#1", "finish#1"]
    # Exactly 3 worker calls (start, yes_branch, finish) — ZERO worker calls for MatchRoute!
    assert len(rt.occurrences.all_occurrences()) == 3


@pytest.mark.asyncio
async def test_graph_reducible_loop_clears_loop_results_and_rejects_irreducible():
    """Reducible loop clears results[Loop(h)] on back-edge; irreducible loop rejected statically."""
    catalog = _test_catalog()
    invoker = OperationInvoker(catalog, InMemoryResourceStore())
    rt = LocalProgramRuntime(catalog, invoker, owner_id="alice")

    loop_cfg = GraphConfig(
        entry_steps=("tick",),
        channels=(StateChannel(name="count", reducer=ChannelReducer.SINGLE, default=0),),
        steps=(
            CallStep(
                uid="tick",
                binding=OperationBinding(
                    operation_key="testing.increment@1", config={"step": 1, "stop_at": 3}
                ),
                input_mapping={"count": "values.count"},
                channel_writes=(ChannelWrite(channel="count", source_expr="results.tick.count"),),
            ),
            CallStep(
                uid="after",
                binding=OperationBinding(operation_key="testing.echo@1", config={"tag": "exited"}),
                input_mapping={"final_count": "values.count"},
            ),
        ),
        routes={
            "tick": RuleRoute(
                rules=(
                    RuleClause(path="results.tick.done", op=ConditionOp.TRUTHY, targets=("after",)),
                ),
                default_targets=("tick",),
            )
        },
        output_mapping={"final": "results.after.final_count"},
    )
    out = await rt.execute_coordinator("lumora.graph@1", loop_cfg.model_dump(mode="json"), {})
    assert out["output"] == {"final": 3}
    assert out["executed_occurrences"] == ["tick#1", "tick#2", "tick#3", "after#1"]

    # Irreducible two-entry loop: entry -> (a, b), a <-> b
    irreducible = GraphConfig(
        entry_steps=("a", "b"),
        steps=(
            CallStep(uid="a", binding=OperationBinding(operation_key="testing.echo@1", config={})),
            CallStep(uid="b", binding=OperationBinding(operation_key="testing.echo@1", config={})),
        ),
        edges=(GraphEdge(source="a", target="b"), GraphEdge(source="b", target="a")),
    )
    with pytest.raises(IrreducibleLoopError):
        validate_graph(irreducible)


@pytest.mark.asyncio
async def test_graph_artifact_claim_check_spills_and_hydrates_large_values():
    """Channel values above inline_value_threshold_bytes spill to BlobArtifactRef and hydrate."""
    catalog = _test_catalog()
    invoker = OperationInvoker(catalog, InMemoryResourceStore())
    rt = LocalProgramRuntime(catalog, invoker, owner_id="alice")

    cfg = GraphConfig(
        entry_steps=("produce",),
        inline_value_threshold_bytes=256,
        channels=(StateChannel(name="big", reducer=ChannelReducer.SINGLE),),
        steps=(
            CallStep(
                uid="produce",
                binding=OperationBinding(
                    operation_key="graph_test.delay@1", config={"large_repeat": 1024}
                ),
                channel_writes=(ChannelWrite(channel="big", source_expr="results.produce"),),
            ),
            CallStep(
                uid="consume",
                binding=OperationBinding(operation_key="testing.echo@1", config={"tag": "read"}),
                input_mapping={"copied": "values.big.blob"},
            ),
        ),
        edges=(GraphEdge(source="produce", target="consume"),),
        output_mapping={"copied": "results.consume.copied"},
    )
    out = await rt.execute_coordinator("lumora.graph@1", cfg.model_dump(mode="json"), {})
    # Raw state holds compact BlobArtifactRef; downstream step hydrates full 1024-char string.
    assert out["values"]["big"]["kind"] == "blob_artifact_ref"
    assert out["values"]["big"]["size_bytes"] > 1000
    assert len(out["output"]["copied"]) == 1024
