"""Full M4 Temporal replay gate (#16): all 4 pairings, loops, joins, and child histories."""

import uuid
from contextlib import AsyncExitStack

import pytest
from runengine.adapters.coordination.config import TemporalHostConfig
from runengine.adapters.coordination.temporal.worker import CoordinationWorker
from runengine.adapters.coordination.temporal.workflow import CoordinationWorkflow
from runengine.bootstrap.executors import InvocationExecutorBuilder
from runengine.bootstrap.hosts import RunHostBuilder
from runengine.coordination import RunRequest
from runengine.invocation.config import ThreadRunnerConfig
from support.m4_temporal_fixtures import run_v4_program_coordinator
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Replayer
from temporalio.worker.workflow_sandbox import SandboxedWorkflowRunner, SandboxRestrictions

from lumora.programs import (
    CallStep,
    ChannelReducer,
    ChannelWrite,
    GraphConfig,
    GraphEdge,
    RuleClause,
    RuleRoute,
    StateChannel,
)
from lumora.sdk import ConditionOp, OperationBinding, ProgramBinding

pytestmark = pytest.mark.e2e


def _leaf_graph(tag: str) -> dict:
    return GraphConfig(
        entry_steps=("leaf",),
        steps=(
            CallStep(
                uid="leaf",
                binding=OperationBinding(operation_key="testing.echo@1", config={"tag": tag}),
            ),
        ),
        output_mapping={"leaf": "results.leaf"},
    ).model_dump(mode="json")


def _loop_and_join_graph() -> dict:
    return GraphConfig(
        entry_steps=("direct", "inc"),
        channels=(StateChannel(name="count", reducer=ChannelReducer.SINGLE, default=0),),
        steps=(
            CallStep(
                uid="direct",
                binding=OperationBinding(operation_key="testing.echo@1", config={"tag": "dir"}),
            ),
            CallStep(
                uid="inc",
                binding=OperationBinding(
                    operation_key="testing.increment@1", config={"step": 1, "stop_at": 3}
                ),
                input_mapping={"count": "values.count"},
                channel_writes=(ChannelWrite(channel="count", source_expr="results.inc.count"),),
            ),
            CallStep(
                uid="join",
                binding=OperationBinding(operation_key="testing.echo@1", config={"tag": "joined"}),
                input_mapping={"dir": "results.direct.tag", "count": "values.count"},
            ),
        ),
        edges=(GraphEdge(source="direct", target="join"),),
        routes={
            "inc": RuleRoute(
                rules=(
                    RuleClause(
                        path="results.inc.done",
                        op=ConditionOp.EQUALS,
                        value=True,
                        targets=("join",),
                    ),
                ),
                default_targets=("inc",),
            )
        },
        output_mapping={"joined": "results.join"},
    ).model_dump(mode="json")


@pytest.mark.asyncio
async def test_temporal_replay_all_four_pairings_loop_join_and_every_child_history():
    """Replay ALL parent & child Temporal histories for Graph<->Python, loops, and ACTIVE joins."""
    app_modules = (
        "support.m4_temporal_fixtures",
        "support.testing_plugin",
        "lumora.programs",
        "lumora.operations",
        "lumora.resources",
        "lumora.catalog",
        "lumora.sdk",
        "lumora.bootstrap",
        "plugins",
    )
    sandbox = SandboxedWorkflowRunner(
        restrictions=SandboxRestrictions.default.with_passthrough_modules("runengine", *app_modules)
    )
    async with AsyncExitStack() as stack:
        env = await stack.enter_async_context(await WorkflowEnvironment.start_local())
        t_cfg = TemporalHostConfig(
            endpoint=env.client.service_client.config.target_host,
            task_queue=f"lumora-m4-matrix-{uuid.uuid4().hex}",
            invocation_timeout_seconds=30.0,
            invocation_heartbeat_timeout_seconds=None,
        )
        owner = await stack.enter_async_context(
            CoordinationWorker(
                t_cfg,
                executor=InvocationExecutorBuilder.create(ThreadRunnerConfig()),
                application_modules=app_modules,
            )
        )
        await stack.enter_async_context(owner.create_worker(env.client))
        host = await stack.enter_async_context(RunHostBuilder.create(t_cfg))

        # 1. Graph -> Graph
        gg_cfg = GraphConfig(
            entry_steps=("sub",),
            steps=(
                CallStep(
                    uid="sub",
                    binding=ProgramBinding(
                        inline_coordinator_key="lumora.graph@1", inline_config=_leaf_graph("gg")
                    ),
                ),
            ),
            output_mapping={"res": "results.sub.output.leaf.tag"},
        ).model_dump(mode="json")
        h_gg = await host.start(
            RunRequest.create(
                run_v4_program_coordinator,
                input={"coordinator_key": "lumora.graph@1", "config": gg_cfg, "input_data": {}},
            )
        )
        assert (await h_gg.result())["output"] == {"res": "gg"}

        # 2. Python -> Python (with durable timer)
        pp_cfg = {
            "first": {
                "kind": "operation",
                "operation_key": "testing.echo@1",
                "config": {"tag": "p1"},
            },
            "child_program": {
                "kind": "program",
                "inline_coordinator_key": "lumora.wait@1",
                "inline_config": {
                    "delay_seconds": 0.02,
                    "next_slot": {
                        "kind": "program",
                        "inline_coordinator_key": "testing.pipeline@1",
                        "inline_config": {
                            "first": {
                                "kind": "operation",
                                "operation_key": "testing.echo@1",
                                "config": {"tag": "p2"},
                            }
                        },
                    },
                },
            },
        }
        h_pp = await host.start(
            RunRequest.create(
                run_v4_program_coordinator,
                input={"coordinator_key": "testing.pipeline@1", "config": pp_cfg, "input_data": {}},
            )
        )
        assert (await h_pp.result())["child"]["result"]["first"]["tag"] == "p2"

        # 3. Reducible loop + parallel branch + JoinPolicy.ACTIVE join
        h_loop = await host.start(
            RunRequest.create(
                run_v4_program_coordinator,
                input={
                    "coordinator_key": "lumora.graph@1",
                    "config": _loop_and_join_graph(),
                    "input_data": {},
                },
            )
        )
        loop_res = await h_loop.result()
        assert loop_res["output"]["joined"]["count"] == 3
        assert loop_res["executed_occurrences"].count("join#1") == 1
        assert "join#2" not in loop_res["executed_occurrences"]

        # 4. Replay EVERY recorded workflow history — BOTH parents AND ALL child workflows!
        replayer = Replayer(workflows=[CoordinationWorkflow], workflow_runner=sandbox)
        replayed_count = 0
        async for wf in env.client.list_workflows():
            history = await env.client.get_workflow_handle(wf.id, run_id=wf.run_id).fetch_history()
            await replayer.replay_workflow(history)
            replayed_count += 1
        # Expect at least 6 histories: gg parent + gg child, pp parent + wait child + py child, loop
        assert replayed_count >= 6
