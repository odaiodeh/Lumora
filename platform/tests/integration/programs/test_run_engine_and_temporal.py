"""Integration & E2E tests for RunEngineProgramRuntime, LocalRunHost, and Temporal replay."""

import inspect
import uuid
from contextlib import AsyncExitStack
from datetime import UTC, datetime
from typing import Any

import pytest
from runengine.adapters.coordination.config import LocalHostConfig, TemporalHostConfig
from runengine.adapters.coordination.temporal.worker import CoordinationWorker
from runengine.adapters.coordination.temporal.workflow import CoordinationWorkflow
from runengine.bootstrap.executors import InvocationExecutorBuilder
from runengine.bootstrap.hosts import RunHostBuilder
from runengine.coordination import RunRequest
from runengine.core.enums import DispatchPhase as EngineDispatchPhase
from runengine.core.enums import FailureOrigin as EngineFailureOrigin
from runengine.core.failure import FailureDescriptor
from runengine.invocation.config import ThreadRunnerConfig
from runengine.invocation.errors import InvocationInfrastructureError
from runengine.invocation.models import InvocationOutcome
from support.m4_temporal_fixtures import (
    run_v4_operation_worker,
    run_v4_program_coordinator,
    run_v4_reconcile_worker,
)
from support.testing_plugin import PLUGIN as TESTING_PLUGIN
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Replayer
from temporalio.worker.workflow_sandbox import SandboxedWorkflowRunner, SandboxRestrictions

from lumora.bootstrap.receiver import invoke_zero_vault_from_run_engine
from lumora.bootstrap.v4 import build_v4_catalog
from lumora.operations import OperationAttemptResult, OperationOutcomeUnknownError
from lumora.programs import (
    CallStep,
    GraphConfig,
    GraphEdge,
    InMemoryBlobStore,
    MatchCase,
    MatchRoute,
    ProgramAccessError,
)
from lumora.programs.adapters.run_engine import (
    PinnedChildRevision,
    PinnedOperationDelivery,
    RunEngineProgramRuntime,
)
from lumora.programs.adapters.run_engine_support import _extract_worker_usage
from lumora.sdk import (
    BudgetReport,
    Effects,
    OperationBinding,
    ProgramBinding,
    ReconcileOutcome,
    ReconcileResult,
)

pytestmark = pytest.mark.integration


def _catalog_with_testing():
    cat = build_v4_catalog()
    cat.register_plugin(TESTING_PLUGIN)
    cat.validate()
    return cat


@pytest.mark.asyncio
async def test_run_engine_runtime_enforces_owner_shares_blobs_and_reconciles():
    """RunEngineProgramRuntime enforces child ownership, shares BlobStore, and runs reconcile."""
    cat = _catalog_with_testing()
    shared_blobs = InMemoryBlobStore()
    ref = await shared_blobs.put(b'{"x":1}')
    reconcile_called = False

    class _FakeOps:
        run_id = "re-1"

        def now(self) -> datetime:
            return datetime.now(UTC)

        async def publish_snapshot(self, snap: Any) -> None:
            pass

        async def publish_event(self, name: str, data: Any) -> None:
            pass

        async def execute(self, req: Any, **kw: Any) -> Any:
            nonlocal reconcile_called
            if ":reconcile:" in req.invocation_id:
                reconcile_called = True
                return InvocationOutcome.from_value(
                    ReconcileResult(
                        outcome=ReconcileOutcome.SUCCEEDED, output={"ok": True}
                    ).model_dump(mode="json")
                )
            raise InvocationInfrastructureError(
                FailureDescriptor(
                    origin=EngineFailureOrigin.INFRASTRUCTURE,
                    error_type="LostConnection",
                    message="lost",
                    dispatch_phase=EngineDispatchPhase.DISPATCHED,
                )
            )

    child_id = uuid.uuid4()
    re_rt = RunEngineProgramRuntime(
        _FakeOps(),  # type: ignore[arg-type]
        catalog=cat,
        operation_worker=run_v4_operation_worker,
        reconcile_worker=run_v4_reconcile_worker,
        child_coordinator_entrypoint=run_v4_program_coordinator,
        blob_store=shared_blobs,
        pinned_revisions={
            f"{child_id}@1": PinnedChildRevision("lumora.graph@1", {}, owner_id="bob")
        },
        pinned_operation_delivery={
            "testing.echo@1": PinnedOperationDelivery(
                effects=Effects.RECONCILABLE, supports_reconcile=True
            )
        },
        owner_id="alice",
    )
    assert await re_rt.load_blob(ref) == b'{"x":1}'
    with pytest.raises(ProgramAccessError):
        await re_rt.start_child(ProgramBinding(program_id=child_id, revision=1), {})
    out = await re_rt.invoke(OperationBinding(operation_key="testing.echo@1", config={}), {})
    assert reconcile_called is True and out == {"ok": True}


@pytest.mark.e2e
@pytest.mark.asyncio
async def test_local_and_temporal_replay_for_graph_and_python_nested_programs():
    """Real Local AND real Temporal replay of Graph->Python and Python->Graph with Replayer."""
    child_py_cfg = {
        "first": {
            "kind": "operation",
            "operation_key": "testing.echo@1",
            "config": {"tag": "py-child"},
        }
    }
    graph_cfg = GraphConfig(
        entry_steps=("route_step",),
        steps=(
            CallStep(
                uid="route_step",
                binding=OperationBinding(operation_key="testing.echo@1", config={"tag": "start"}),
                input_mapping={"branch": "input.branch"},
            ),
            CallStep(
                uid="py_branch",
                binding=ProgramBinding(
                    inline_coordinator_key="testing.pipeline@1",
                    inline_config=child_py_cfg,
                ),
                input_mapping={"x": "results.route_step.tag"},
            ),
            CallStep(
                uid="join_step",
                binding=OperationBinding(operation_key="testing.echo@1", config={"tag": "joined"}),
                input_mapping={"from_child": "results.py_branch.first.tag"},
            ),
        ),
        routes={
            "route_step": MatchRoute(
                source_expr="results.route_step.branch",
                cases=(MatchCase(equals="go", targets=("py_branch",)),),
                default_end=True,
            )
        },
        edges=(GraphEdge(source="py_branch", target="join_step"),),
        output_mapping={"joined": "results.join_step.from_child"},
    ).model_dump(mode="json")

    payload = {
        "coordinator_key": "lumora.graph@1",
        "config": graph_cfg,
        "input_data": {"branch": "go"},
        "owner_id": "alice",
    }

    async with RunHostBuilder.create(LocalHostConfig(default_target=ThreadRunnerConfig())) as local:
        h_local = await local.start(RunRequest.create(run_v4_program_coordinator, input=payload))
        assert (await h_local.result())["output"] == {"joined": "py-child"}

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
            task_queue=f"lumora-m4-replay-{uuid.uuid4().hex}",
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

        h_gp = await host.start(RunRequest.create(run_v4_program_coordinator, input=payload))
        assert (await h_gp.result())["output"] == {"joined": "py-child"}

        py_root_payload = {
            "coordinator_key": "testing.pipeline@1",
            "config": {
                "first": {
                    "kind": "operation",
                    "operation_key": "testing.echo@1",
                    "config": {},
                },
                "child_program": {
                    "kind": "program",
                    "inline_coordinator_key": "lumora.wait@1",
                    "inline_config": {
                        "delay_seconds": 0.05,
                        "next_slot": {
                            "kind": "program",
                            "inline_coordinator_key": "lumora.graph@1",
                            "inline_config": graph_cfg,
                        },
                    },
                },
            },
            "input_data": {"branch": "go"},
            "owner_id": "alice",
        }
        h_pg = await host.start(
            RunRequest.create(run_v4_program_coordinator, input=py_root_payload)
        )
        pg_res = await h_pg.result()
        assert pg_res["child"]["result"]["output"] == {"joined": "py-child"}

        replayer = Replayer(workflows=[CoordinationWorkflow], workflow_runner=sandbox)
        replayed = 0
        async for wf in env.client.list_workflows():
            history = await env.client.get_workflow_handle(wf.id, run_id=wf.run_id).fetch_history()
            await replayer.replay_workflow(history)
            replayed += 1
        assert replayed >= 5


@pytest.mark.asyncio
async def test_run_engine_reconcile_failure_and_zero_vault_worker_wire_contract():
    # 1. _extract_worker_usage unwraps OperationAttemptResult.model_dump(mode='json').
    wire = OperationAttemptResult(
        contract_key="testing.json@1",
        output={"data": {"x": 42}},
        usage=(BudgetReport(cost_microusd=120, input_tokens=10, output_tokens=5),),
    ).model_dump(mode="json")
    unwrapped, cost, tokens = _extract_worker_usage(InvocationOutcome.from_value(wire))
    assert unwrapped == {"data": {"x": 42}}
    assert cost == 120 and tokens == 15

    # 2. invoke_zero_vault_from_run_engine accepts all RunEngineProgramRuntime worker kwargs.
    sig = inspect.signature(invoke_zero_vault_from_run_engine)
    for kw in (
        "operation_key",
        "config",
        "input_data",
        "owner_id",
        "occurrence_key",
        "placement_profile",
        "approval_policy",
        "call_key",
        "execution_id",
        "root_execution_id",
    ):
        assert kw in sig.parameters

    # 3. Failed reconcile outcome yields OperationOutcomeUnknownError (not ValidationError).
    cat = _catalog_with_testing()
    seen_reconcile_attempts: list[int] = []

    class _FailingReconcileOps:
        run_id = "re-fail-rec"

        def now(self) -> datetime:
            return datetime.now(UTC)

        async def publish_snapshot(self, snap: Any) -> None:
            pass

        async def publish_event(self, name: str, data: Any) -> None:
            pass

        async def execute(self, req: Any, **kw: Any) -> Any:
            if ":reconcile:" in req.invocation_id:
                seen_reconcile_attempts.append(req.kwargs["attempt"])
                return InvocationOutcome.from_failure(
                    FailureDescriptor(
                        origin=EngineFailureOrigin.INFRASTRUCTURE,
                        error_type="ReconcileUnavailable",
                        message="reconcile endpoint down",
                        dispatch_phase=EngineDispatchPhase.DISPATCHED,
                    )
                )
            raise InvocationInfrastructureError(
                FailureDescriptor(
                    origin=EngineFailureOrigin.INFRASTRUCTURE,
                    error_type="LostConnection",
                    message="lost",
                    dispatch_phase=EngineDispatchPhase.DISPATCHED,
                )
            )

    rt = RunEngineProgramRuntime(
        _FailingReconcileOps(),  # type: ignore[arg-type]
        catalog=cat,
        owner_id="alice",
        operation_worker=run_v4_operation_worker,
        reconcile_worker=run_v4_reconcile_worker,
        child_coordinator_entrypoint=run_v4_program_coordinator,
        pinned_operation_delivery={
            "testing.echo@1": PinnedOperationDelivery(
                effects=Effects.RECONCILABLE, supports_reconcile=True
            )
        },
    )
    with pytest.raises(OperationOutcomeUnknownError):
        await rt.invoke(OperationBinding(operation_key="testing.echo@1"), {"data": {"k": 1}})
    assert seen_reconcile_attempts == [1]
