"""Focused tests for lumora.graph@1 loop/join interactions, frontier cancellation, and blobs."""

import asyncio
import hashlib
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest
from pydantic import BaseModel, ConfigDict
from support.testing_plugin import PLUGIN as TESTING_PLUGIN
from support.testing_plugin import TestingJsonContract, TestingPayload

from lumora.bootstrap.v4 import build_v4_catalog
from lumora.operations import OperationInvoker
from lumora.programs import (
    CallStep,
    ChannelReducer,
    ChannelWrite,
    FileBlobStore,
    GraphConfig,
    GraphEdge,
    GraphValidationError,
    LocalProgramRuntime,
    MatchCase,
    MatchRoute,
    RuleClause,
    RuleRoute,
    StateChannel,
    validate_graph,
)
from lumora.programs.graph.state import GraphState
from lumora.resources.store import InMemoryResourceStore
from lumora.sdk import (
    ConditionOp,
    Effects,
    Mediation,
    OperationBinding,
    OperationContext,
    Plugin,
    operation_type,
)

pytestmark = pytest.mark.unit


def _catalog_with_testing():
    cat = build_v4_catalog()
    cat.register_plugin(TESTING_PLUGIN)
    cat.validate()
    return cat


@pytest.mark.asyncio
async def test_join_active_with_loop_branch_executes_join_once():
    """A loop branch feeding a JoinPolicy.ACTIVE join executes the join exactly once."""
    cat = _catalog_with_testing()
    rt = LocalProgramRuntime(cat, OperationInvoker(cat, InMemoryResourceStore()), owner_id="alice")
    cfg = GraphConfig(
        entry_steps=("direct", "loop_step"),
        channels=(StateChannel(name="count", reducer=ChannelReducer.SINGLE, default=0),),
        steps=(
            CallStep(
                uid="direct",
                binding=OperationBinding(operation_key="testing.echo@1", config={"tag": "dir"}),
            ),
            CallStep(
                uid="loop_step",
                binding=OperationBinding(
                    operation_key="testing.increment@1", config={"step": 1, "stop_at": 2}
                ),
                input_mapping={"count": "values.count"},
                channel_writes=(
                    ChannelWrite(channel="count", source_expr="results.loop_step.count"),
                ),
            ),
            CallStep(
                uid="join",
                binding=OperationBinding(operation_key="testing.echo@1", config={"tag": "done"}),
                input_mapping={"dir_tag": "results.direct.tag", "loop_count": "values.count"},
            ),
        ),
        edges=(GraphEdge(source="direct", target="join"),),
        routes={
            "loop_step": RuleRoute(
                rules=(
                    RuleClause(
                        path="results.loop_step.done",
                        op=ConditionOp.EQUALS,
                        value=True,
                        targets=("join",),
                    ),
                ),
                default_targets=("loop_step",),
            )
        },
        output_mapping={"joined": "results.join"},
    )
    out = await rt.execute_coordinator("lumora.graph@1", cfg.model_dump(mode="json"), {})
    assert out["executed_occurrences"].count("join#1") == 1
    assert "join#2" not in out["executed_occurrences"]
    assert out["output"]["joined"]["loop_count"] == 2


def test_graph_validation_handles_disconnected_predecessors_and_rejects_bad_uid_or_literal():
    """Dominator analysis handles unreachable predecessors; bad UIDs and $literal JSON fail."""
    disconnected = GraphConfig(
        entry_steps=("a",),
        steps=(
            CallStep(uid="a", binding=OperationBinding(operation_key="testing.echo@1", config={})),
            CallStep(uid="b", binding=OperationBinding(operation_key="testing.echo@1", config={})),
        ),
        edges=(GraphEdge(source="b", target="a"),),
    )
    assert "a" in validate_graph(disconnected).dominators

    with pytest.raises(ValueError, match="must not contain"):
        CallStep(uid="a.b", binding=OperationBinding(operation_key="testing.echo@1", config={}))

    bad_lit = GraphConfig(
        entry_steps=("a",),
        steps=(
            CallStep(
                uid="a",
                binding=OperationBinding(operation_key="testing.echo@1", config={}),
                input_mapping={"x": "$literal:{bad-json"},
            ),
        ),
    )
    with pytest.raises(GraphValidationError, match="Invalid JSON"):
        validate_graph(bad_lit)


@pytest.mark.asyncio
async def test_loop_internal_joins_never_deadlock():
    """Two branches selecting two joins inside a reducible loop complete cleanly."""
    cat = _catalog_with_testing()
    rt = LocalProgramRuntime(cat, OperationInvoker(cat, InMemoryResourceStore()), owner_id="alice")
    loop_cfg = GraphConfig(
        entry_steps=("hdr",),
        channels=(StateChannel(name="iter", reducer=ChannelReducer.SINGLE, default=0),),
        steps=(
            CallStep(
                uid="hdr",
                binding=OperationBinding(
                    operation_key="testing.increment@1", config={"step": 1, "stop_at": 2}
                ),
                input_mapping={"count": "values.iter"},
                channel_writes=(ChannelWrite(channel="iter", source_expr="results.hdr.count"),),
            ),
            CallStep(uid="b1", binding=OperationBinding(operation_key="testing.echo@1", config={})),
            CallStep(uid="b2", binding=OperationBinding(operation_key="testing.echo@1", config={})),
            CallStep(uid="j1", binding=OperationBinding(operation_key="testing.echo@1", config={})),
            CallStep(uid="j2", binding=OperationBinding(operation_key="testing.echo@1", config={})),
            CallStep(
                uid="latch",
                binding=OperationBinding(operation_key="testing.echo@1", config={}),
                input_mapping={"done": "results.hdr.done"},
            ),
        ),
        edges=(
            GraphEdge(source="hdr", target="j1"),
            GraphEdge(source="hdr", target="j2"),
            GraphEdge(source="b1", target="j1"),
            GraphEdge(source="b2", target="j2"),
            GraphEdge(source="j1", target="latch"),
            GraphEdge(source="j2", target="latch"),
        ),
        routes={
            "hdr": MatchRoute(
                source_expr="values.iter",
                cases=(MatchCase(equals=1, targets=("b1",)),),
                default_targets=("b2",),
            ),
            "latch": RuleRoute(
                rules=(
                    RuleClause(
                        path="results.latch.done", op=ConditionOp.EQUALS, value=True, end=True
                    ),
                ),
                default_targets=("hdr",),
            ),
        },
    )
    out = await rt.execute_coordinator("lumora.graph@1", loop_cfg.model_dump(mode="json"), {})
    assert "latch#2" in out["executed_occurrences"]


@pytest.mark.asyncio
async def test_route_preserves_unconditional_edges_from_same_step():
    """A MatchRoute on a step does not suppress unconditional GraphEdges from that step."""
    cat = _catalog_with_testing()
    rt = LocalProgramRuntime(cat, OperationInvoker(cat, InMemoryResourceStore()), owner_id="alice")
    cfg = GraphConfig(
        entry_steps=("start",),
        steps=(
            CallStep(
                uid="start",
                binding=OperationBinding(operation_key="testing.echo@1", config={"tag": "go"}),
            ),
            CallStep(
                uid="always",
                binding=OperationBinding(operation_key="testing.echo@1", config={"tag": "always"}),
            ),
            CallStep(
                uid="routed",
                binding=OperationBinding(operation_key="testing.echo@1", config={"tag": "routed"}),
            ),
        ),
        edges=(GraphEdge(source="start", target="always"),),
        routes={
            "start": MatchRoute(
                source_expr="results.start.tag",
                cases=(MatchCase(equals="go", targets=("routed",)),),
            )
        },
    )
    out = await rt.execute_coordinator("lumora.graph@1", cfg.model_dump(mode="json"), {})
    assert "always#1" in out["executed_occurrences"] and "routed#1" in out["executed_occurrences"]


@pytest.mark.asyncio
async def test_file_blob_store_survives_restart_and_hydrates_step_results(tmp_path: Path):
    """FileBlobStore persists across instances and GraphState hydrates BlobArtifactRef lookups."""
    cat = _catalog_with_testing()
    blobs = FileBlobStore(tmp_path / "blobs")
    payload = b'{"tag":"hydrated-from-disk"}'
    ref = await blobs.put(payload)

    fresh_blobs = FileBlobStore(tmp_path / "blobs")
    assert await fresh_blobs.get(ref) == payload

    st = GraphState({}, ())
    st.record_step_result(
        "produce",
        {
            "kind": "blob_artifact_ref",
            "ref": ref,
            "sha256": hashlib.sha256(payload).hexdigest(),
            "size_bytes": len(payload),
            "media_type": "application/json",
        },
        occurrence_key="produce#1",
        call_key="produce#1",
    )
    rt = LocalProgramRuntime(
        cat,
        OperationInvoker(cat, InMemoryResourceStore()),
        owner_id="alice",
        blob_store=fresh_blobs,
    )
    assert await st.resolve_expr("results.produce.tag", rt) == "hydrated-from-disk"


@pytest.mark.asyncio
async def test_parallel_frontier_cancels_surviving_sibling_on_failure():
    """When one parallel frontier step fails, surviving siblings are cancelled before returning."""
    cat = _catalog_with_testing()
    sibling_finished = False

    class _Empty(BaseModel):
        model_config = ConfigDict(extra="forbid")

    @operation_type(
        "t_par.fail@1",
        implements=TestingJsonContract,
        config=_Empty,
        effects=Effects.PURE,
        mediation=Mediation.FULL,
    )
    class _FailOp:
        @staticmethod
        async def execute(
            input_data: TestingPayload, cfg: _Empty, deps: Mapping[str, Any], ctx: OperationContext
        ):
            await asyncio.sleep(0.01)
            raise RuntimeError("boom")

    @operation_type(
        "t_par.slow@1",
        implements=TestingJsonContract,
        config=_Empty,
        effects=Effects.UNSAFE,
        mediation=Mediation.FULL,
    )
    class _SlowOp:
        @staticmethod
        async def execute(
            input_data: TestingPayload, cfg: _Empty, deps: Mapping[str, Any], ctx: OperationContext
        ):
            nonlocal sibling_finished
            await asyncio.sleep(0.2)
            sibling_finished = True
            return {"done": True}

    cat.register_plugin(Plugin(key="t_par", version="1.0.0", operations=(_FailOp, _SlowOp)))
    cat.validate()
    rt = LocalProgramRuntime(cat, OperationInvoker(cat, InMemoryResourceStore()), owner_id="alice")
    par_cfg = GraphConfig(
        entry_steps=("f", "s"),
        steps=(
            CallStep(uid="f", binding=OperationBinding(operation_key="t_par.fail@1", config={})),
            CallStep(uid="s", binding=OperationBinding(operation_key="t_par.slow@1", config={})),
        ),
    ).model_dump(mode="json")
    with pytest.raises(Exception):
        await rt.execute_coordinator("lumora.graph@1", par_cfg, {})
    await asyncio.sleep(0.05)
    assert sibling_finished is False
