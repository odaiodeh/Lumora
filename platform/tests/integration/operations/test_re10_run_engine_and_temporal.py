"""Integration & E2E tests for RE-10 delivery on Run Engine LocalRunHost and Temporal."""

import uuid
from contextlib import AsyncExitStack
from pathlib import Path

import pytest
from runengine.adapters.coordination.config import TemporalHostConfig
from runengine.adapters.coordination.local.host import LocalRunHost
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
from runengine.invocation.models import InvocationOutcome, InvocationRequest
from runengine.invocation.ports import InvocationExecutor
from runengine.invocation.service import InvocationService
from support.re10_fixtures import (
    coord_reconcilable_timeout_recovers,
    coord_unsafe_dispatched_fail,
    coord_unsafe_pre_dispatch_retry,
    coord_unsafe_timeout_unknown,
)
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Replayer
from temporalio.worker.workflow_sandbox import SandboxedWorkflowRunner, SandboxRestrictions

pytestmark = pytest.mark.integration


class _PreDispatchOnceExecutor(InvocationExecutor):
    """Fails the first attempt of `target_invocation_id` with genuine PRE_DISPATCH before launch."""

    def __init__(self, inner: InvocationExecutor, *, target_invocation_id: str) -> None:
        self._inner = inner
        self._target = target_invocation_id
        self.pre_dispatch_failures = 0

    async def invoke(self, request: InvocationRequest) -> InvocationOutcome:
        if request.invocation_id == self._target and self.pre_dispatch_failures == 0:
            self.pre_dispatch_failures += 1
            failure = FailureDescriptor(
                origin=EngineFailureOrigin.INFRASTRUCTURE,
                error_type="PreDispatchPlacementRefusal",
                message="No worker polled before launch",
                retryable=True,
                dispatch_phase=EngineDispatchPhase.PRE_DISPATCH,
            )
            raise InvocationInfrastructureError(failure.message, failure=failure)
        return await self._inner.invoke(request)

    def clean(self) -> None:
        self._inner.clean()


@pytest.mark.asyncio
async def test_re10_local_host_delivery_semantics(tmp_path: Path):
    pre_exec = _PreDispatchOnceExecutor(
        InvocationExecutorBuilder.create(ThreadRunnerConfig()),
        target_invocation_id="unsafe-pre-dispatch",
    )
    host = LocalRunHost(InvocationService(pre_exec), delivery_max_attempts=3)
    async with host:
        c1 = tmp_path / "local_dispatched.log"
        handle1 = await host.start(
            RunRequest.create(coord_unsafe_dispatched_fail, input={"counter_file": str(c1)})
        )
        res1 = await handle1.result()
        assert res1 == {
            "kind": "outcome_unknown",
            "dispatch_phase": "dispatched",
            "retryable": False,
        }
        assert len(c1.read_text().splitlines()) == 1

        c2 = tmp_path / "local_timeout.log"
        handle2 = await host.start(
            RunRequest.create(coord_unsafe_timeout_unknown, input={"counter_file": str(c2)})
        )
        res2 = await handle2.result()
        assert res2 == {
            "kind": "outcome_unknown",
            "dispatch_phase": "unknown",
            "retryable": False,
        }
        assert len(c2.read_text().splitlines()) == 1

        c3 = tmp_path / "local_pre.log"
        handle3 = await host.start(
            RunRequest.create(coord_unsafe_pre_dispatch_retry, input={"counter_file": str(c3)})
        )
        res3 = await handle3.result()
        assert res3 == {"result": {"recovered": True, "calls": 1}}
        assert pre_exec.pre_dispatch_failures == 1
        assert len(c3.read_text().splitlines()) == 1

        c4 = tmp_path / "local_reconcile.log"
        handle4 = await host.start(
            RunRequest.create(coord_reconcilable_timeout_recovers, input={"counter_file": str(c4)})
        )
        res4 = await handle4.result()
        assert res4 == {"result": {"reconciled": True, "total_events": 2}}
        assert c4.read_text().splitlines() == ["slow_timeout", "reconciled"]


@pytest.mark.e2e
@pytest.mark.asyncio
async def test_re10_temporal_max_attempts_one_overrides_worker_default_and_replays(tmp_path: Path):
    """Real Temporal server with delivery_max_attempts=3 proves RE-10 max_attempts=1 & replay."""
    app_modules = ("support.re10_fixtures", "lumora.operations", "lumora.sdk")
    sandbox = SandboxedWorkflowRunner(
        restrictions=SandboxRestrictions.default.with_passthrough_modules("runengine", *app_modules)
    )
    pre_exec = _PreDispatchOnceExecutor(
        InvocationExecutorBuilder.create(ThreadRunnerConfig()),
        target_invocation_id="unsafe-pre-dispatch",
    )
    async with AsyncExitStack() as stack:
        env = await stack.enter_async_context(await WorkflowEnvironment.start_local())
        cfg = TemporalHostConfig(
            endpoint=env.client.service_client.config.target_host,
            task_queue=f"lumora-m3-re10-{uuid.uuid4().hex}",
            invocation_timeout_seconds=30.0,
            invocation_heartbeat_timeout_seconds=None,
            delivery_max_attempts=3,
        )
        owner = await stack.enter_async_context(
            CoordinationWorker(
                cfg,
                executor=pre_exec,
                application_modules=app_modules,
            )
        )
        await stack.enter_async_context(owner.create_worker(env.client))
        host = await stack.enter_async_context(RunHostBuilder.create(cfg))

        c_timeout = tmp_path / "temporal_timeout.log"
        h_timeout = await host.start(
            RunRequest.create(coord_unsafe_timeout_unknown, input={"counter_file": str(c_timeout)})
        )
        out_timeout = await h_timeout.result()
        assert out_timeout == {
            "kind": "outcome_unknown",
            "dispatch_phase": "unknown",
            "retryable": False,
        }
        assert len(c_timeout.read_text().splitlines()) == 1

        c_disp = tmp_path / "temporal_disp.log"
        h_disp = await host.start(
            RunRequest.create(coord_unsafe_dispatched_fail, input={"counter_file": str(c_disp)})
        )
        out_disp = await h_disp.result()
        assert out_disp == {
            "kind": "outcome_unknown",
            "dispatch_phase": "dispatched",
            "retryable": False,
        }
        assert len(c_disp.read_text().splitlines()) == 1

        c_pre = tmp_path / "temporal_pre.log"
        h_pre = await host.start(
            RunRequest.create(coord_unsafe_pre_dispatch_retry, input={"counter_file": str(c_pre)})
        )
        out_pre = await h_pre.result()
        assert out_pre == {"result": {"recovered": True, "calls": 1}}
        assert pre_exec.pre_dispatch_failures == 1

        c_rec = tmp_path / "temporal_rec.log"
        h_rec = await host.start(
            RunRequest.create(
                coord_reconcilable_timeout_recovers, input={"counter_file": str(c_rec)}
            )
        )
        out_rec = await h_rec.result()
        assert out_rec == {"result": {"reconciled": True, "total_events": 2}}

        replayer = Replayer(workflows=[CoordinationWorkflow], workflow_runner=sandbox)
        for run_id in (h_timeout.run_id, h_disp.run_id, h_pre.run_id, h_rec.run_id):
            history = await env.client.get_workflow_handle(run_id).fetch_history()
            await replayer.replay_workflow(history)
