"""Tests for core composition coordinators, all 4 pairings, substitution, and C8 cursor."""

import pytest
from support.testing_plugin import PLUGIN as TESTING_PLUGIN

from lumora.bootstrap.v4 import build_v4_catalog
from lumora.operations import OperationInvoker
from lumora.programs import (
    CallStep,
    GraphConfig,
    GraphEdge,
    InMemoryProgramStore,
    LocalProgramRuntime,
)
from lumora.programs.revisions import ProgramPublishService
from lumora.resources.store import InMemoryResourceStore
from lumora.sdk import ImportedEnvironmentSpec, OperationBinding, ProgramBinding

pytestmark = pytest.mark.unit


def _catalog():
    catalog = build_v4_catalog()
    catalog.register_plugin(TESTING_PLUGIN)
    catalog.validate()
    return catalog


@pytest.mark.asyncio
async def test_core_composition_map_repeat_choose_and_wait():
    catalog = _catalog()
    rt = LocalProgramRuntime(
        catalog, OperationInvoker(catalog, InMemoryResourceStore()), owner_id="alice"
    )

    # lumora.map@1
    map_out = await rt.execute_coordinator(
        "lumora.map@1",
        {"body": {"kind": "operation", "operation_key": "testing.echo@1", "config": {"tag": "m"}}},
        {"items": [{"n": 1}, {"n": 2}, {"n": 3}]},
    )
    assert [r["n"] for r in map_out["results"]] == [1, 2, 3]
    assert map_out["count"] == 3

    # lumora.repeat@1
    rep_out = await rt.execute_coordinator(
        "lumora.repeat@1",
        {
            "body": {
                "kind": "operation",
                "operation_key": "testing.increment@1",
                "config": {"step": 1, "stop_at": 3},
            },
            "max_iterations": 10,
            "stop_field": "done",
            "stop_equals": True,
        },
        {"count": 0},
    )
    assert rep_out["iterations"] == 3 and rep_out["stopped_early"] is True
    assert rep_out["result"]["count"] == 3

    # lumora.choose@1
    choose_out = await rt.execute_coordinator(
        "lumora.choose@1",
        {
            "selector_field": "mode",
            "branches": {
                "fast": {
                    "kind": "operation",
                    "operation_key": "testing.echo@1",
                    "config": {"tag": "fast-path"},
                },
                "slow": {
                    "kind": "operation",
                    "operation_key": "testing.echo@1",
                    "config": {"tag": "slow-path"},
                },
            },
        },
        {"mode": "fast"},
    )
    assert choose_out["branch"] == "fast" and choose_out["result"]["tag"] == "fast-path"

    # lumora.wait@1
    wait_out = await rt.execute_coordinator(
        "lumora.wait@1",
        {
            "delay_seconds": 0.01,
            "next_slot": {
                "kind": "operation",
                "operation_key": "testing.echo@1",
                "config": {"tag": "after-wait"},
            },
        },
        {"hello": "world"},
    )
    assert wait_out["result"]["tag"] == "after-wait"


@pytest.mark.asyncio
async def test_all_four_visual_python_pairings_pinned_inline_and_c8_cursor():
    """Verify Graph->Graph, Graph->Python, Python->Graph, Python->Python, substitution, cursor."""
    catalog = _catalog()
    res_store = InMemoryResourceStore()
    prog_store = InMemoryProgramStore()
    publisher = ProgramPublishService(catalog, prog_store, res_store)

    # Publish a pinned Visual Graph child (child_graph@1)
    leaf_graph_cfg = GraphConfig(
        entry_steps=("leaf",),
        steps=(
            CallStep(
                uid="leaf",
                binding=OperationBinding(operation_key="testing.echo@1", config={"tag": "leaf-g"}),
                input_mapping={"v": "input.v"},
            ),
        ),
        output_mapping={"leaf_tag": "results.leaf.tag", "v": "results.leaf.v"},
    ).model_dump(mode="json")
    g_draft = await publisher.create_draft(
        "alice", name="leaf-graph", coordinator_key="lumora.graph@1", config=leaf_graph_cfg
    )
    g_rev = await publisher.publish(g_draft.program_id, "alice")

    # Publish a pinned Python child (child_python@1)
    py_child_cfg = {
        "first": {"kind": "operation", "operation_key": "testing.echo@1", "config": {"tag": "py-1"}}
    }
    p_draft = await publisher.create_draft(
        "alice", name="leaf-py", coordinator_key="testing.pipeline@1", config=py_child_cfg
    )
    p_rev = await publisher.publish(p_draft.program_id, "alice")

    rt = LocalProgramRuntime(
        catalog,
        OperationInvoker(catalog, res_store),
        owner_id="alice",
        program_store=prog_store,
        environment_bindings={"workspace": "env-root-ws"},
    )

    # 1. Graph -> Graph (pinned) AND 2. Graph -> Python (pinned)
    g_parent_cfg = GraphConfig(
        entry_steps=("call_g",),
        environments={"workspace": ImportedEnvironmentSpec()},
        steps=(
            CallStep(
                uid="call_g",
                binding=ProgramBinding(
                    program_id=g_rev.program_id,
                    revision=g_rev.revision,
                    environment_imports={"child_ws": "workspace"},
                ),
                input_mapping={"v": "input.v"},
            ),
            CallStep(
                uid="call_py",
                binding=ProgramBinding(program_id=p_rev.program_id, revision=p_rev.revision),
                input_mapping={"v": "results.call_g.output.v"},
            ),
        ),
        edges=(GraphEdge(source="call_g", target="call_py"),),
        output_mapping={
            "g_tag": "results.call_g.output.leaf_tag",
            "py_tag": "results.call_py.first.tag",
        },
    ).model_dump(mode="json")
    gp_out = await rt.execute_coordinator("lumora.graph@1", g_parent_cfg, {"v": 99})
    assert gp_out["output"] == {"g_tag": "leaf-g", "py_tag": "py-1"}

    # Verify environment_imports propagated cleanly to child runtime
    child_rts = list(rt.child_runtimes.values())
    assert any(c.environment_bindings.get("child_ws") == "env-root-ws" for c in child_rts)

    # 3. Python -> Graph (owned inline body!) AND 4. Python -> Python (pinned via ProgramSlot!)
    py_parent_cfg = {
        "first": {
            "kind": "program",
            "inline_coordinator_key": "lumora.graph@1",
            "inline_config": leaf_graph_cfg,
        },
        "child_program": {
            "kind": "program",
            "program_id": str(p_rev.program_id),
            "revision": p_rev.revision,
        },
    }
    pp_out = await rt.execute_coordinator("testing.pipeline@1", py_parent_cfg, {"v": 7})
    assert pp_out["first"]["output"]["leaf_tag"] == "leaf-g"
    assert pp_out["child"]["first"]["tag"] == "py-1"

    # C8 resumable occurrence cursor pagination
    page1 = rt.occurrences.list_since(after_cursor=0, limit=2)
    assert (
        len(page1.items) == 2
        and page1.has_more is True
        and page1.next_cursor == page1.items[-1].cursor
    )
    page2 = rt.occurrences.list_since(after_cursor=page1.next_cursor or 0, limit=10)
    assert len(page2.items) == 2 and page2.has_more is False
    assert {item.occurrence_key for item in page1.items + page2.items} == {
        "call_g#1",
        "call_py#1",
        "first#1",
        "child#1",
    }
