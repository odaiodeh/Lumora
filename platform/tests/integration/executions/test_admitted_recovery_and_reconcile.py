"""Integration tests for nested budgets, work limits, recovery, approval close & env reconcile."""

import asyncio
import tempfile
from contextlib import AsyncExitStack
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from pydantic import BaseModel, ConfigDict, SecretStr
from runengine.adapters.coordination.config import LocalHostConfig
from runengine.coordination.targets import EnvironmentTarget
from runengine.invocation.config import K8sRunnerConfig, ThreadRunnerConfig
from runengine.invocation.envelope import AttemptOrigin, bind_attempt_envelope
from runengine.invocation.environments import EnvironmentRef, environment_key
from runengine.invocation.models import InvocationOutcome

from lumora.admissions import AdmitExecutionRequest
from lumora.api.app import create_app
from lumora.bootstrap import admitted_coordinator, receiver
from lumora.bootstrap.admitted_reconcile import run_named_env_reconcile
from lumora.bootstrap.platform import compose_platform
from lumora.bootstrap.settings.platform_settings import (
    AuthenticationKind,
    PlatformSettings,
    StorageKind,
)
from lumora.bootstrap.worker_context import BoundWorkerExecutor, WorkerRuntimeServices
from lumora.budgets import ExecutionBudgetSpec, LedgerEntryKey, LedgerEntryStatus
from lumora.catalog import Catalog
from lumora.executions.domain.budgets import WorkLimit, WorkLimitExceeded, WorkLimits
from lumora.executions.gateway import GatewayAccessDeniedError
from lumora.executions.gateway.adapters.dispatch_store import AttemptDispatchRegistration
from lumora.executions.gateway.adapters.step_closure import (
    attach_narrowed_budget_scope,
    reserve_step_budget_entry,
)
from lumora.operations.host import LocalWorkspaceFiles
from lumora.programs.adapters.run_engine_support import TrackedChildHandle
from lumora.programs.occurrences import StepOccurrenceStatus
from lumora.sdk import (
    ApprovalDecision,
    Contract,
    DispatchPhase,
    Effects,
    Mediation,
    OperationBinding,
    OperationContext,
    OwnedEnvironmentSpec,
    Plugin,
    ReconcileOutcome,
    ReconcileResult,
    RetryPolicy,
    WorkspaceFiles,
    contract,
    operation_type,
)

from .conftest import serve_asgi_all_interfaces

pytestmark = pytest.mark.integration


def _settings(tmp_path: Path, *, gateway_url: str = "http://127.0.0.1:18091") -> PlatformSettings:
    return PlatformSettings(
        host=LocalHostConfig(default_target=ThreadRunnerConfig()),
        storage=StorageKind.MEMORY,
        authentication=AuthenticationKind.DEVELOPMENT,
        development_user="user:alice",
        artifact_directory=tmp_path / "artifacts",
        credential_encryption_key=SecretStr("test-encryption-key-reconcile-32b!"),
        attempt_token_signing_key=SecretStr("test-signing-key-reconcile-32bytes!"),
        attempt_gateway_url=gateway_url,
        cron_poll_interval_seconds=0.0,
        execution_profiles={
            "trusted-worker": ThreadRunnerConfig(),
            "k8s-sandbox": K8sRunnerConfig(image="lumora-receiver:v4-m8"),
        },
        default_execution_profile="trusted-worker",
    )


@pytest.mark.asyncio
async def test_nested_budget_caps_token_estimates_and_child_work_limits(tmp_path: Path):
    """3-level B-02 caps (100->50->10), token reserve estimates, and WorkLimits(max_children=0)."""
    async with AsyncExitStack() as stack:
        proxy_app = FastAPI()
        port = await stack.enter_async_context(serve_asgi_all_interfaces(proxy_app))
        gw_url = f"http://127.0.0.1:{port}"
        services = await stack.enter_async_context(
            compose_platform(_settings(tmp_path, gateway_url=gw_url))
        )
        proxy_app.mount(
            "/",
            create_app(
                authenticate=services.authenticate,
                attempt_gateway=services.attempt_gateway,
                admissions=services.admissions,
            ),
        )
        assert services.budget_ledger is not None

        # 1. 3-level nested budget cap (100 -> 50 -> 10) + token-capped reserve estimate!
        draft = await services.program_publisher.create_draft(
            "user:alice", name="nested-cap-prog", coordinator_key="lumora.graph@1",
            config={
                "entry_steps": ["s1"],
                "steps": [{
                    "uid": "s1",
                    "binding": {
                        "kind": "operation", "operation_key": "artifacts.store@1", "config": {},
                    },
                }],
            },
        )
        rev = await services.program_publisher.publish(draft.program_id, "user:alice")
        adm = await services.admissions.admit(
            AdmitExecutionRequest(
                tenant_id="default",
                principal_id="user:alice",
                program_id=rev.program_id,
                program_revision=rev.revision,
                budget_spec=ExecutionBudgetSpec(max_cost_microusd=100, max_tokens=5),
            )
        )
        assert adm.budget is not None
        child_scopes = await attach_narrowed_budget_scope(
            services.budget_ledger,
            adm,
            scope_tag="child:c1",
            budget_cap_microusd=50,
            parent_scope_ids=adm.budget.scope_ids,
        )
        op_scopes = await attach_narrowed_budget_scope(
            services.budget_ledger,
            adm,
            scope_tag="op:s1",
            budget_cap_microusd=10,
            parent_scope_ids=child_scopes,
        )
        assert len(op_scopes) == 3

        lkey, _, _, _ = await reserve_step_budget_entry(
            services.budget_ledger,
            adm,
            execution_id=adm.execution_id,
            call_key="tok#1",
            attempt=1,
            reserved_microusd=None,
            budget_cap_microusd=None,
            parent_scope_ids=op_scopes,
        )
        assert lkey is not None
        entry = await services.budget_ledger.get_entry(adm.root_execution_id, lkey)
        assert entry is not None
        assert entry.reserved_microusd > 0
        assert entry.reserved_tokens > 0

        # 2. Root with WorkLimits(max_children=0) rejects durable child start before launch!
        parent_draft = await services.program_publisher.create_draft(
            "user:alice", name="parent-blocked-child", coordinator_key="lumora.graph@1",
            config={
                "entry_steps": ["sub"],
                "steps": [{
                    "uid": "sub",
                    "binding": {
                        "kind": "program", "program_id": str(rev.program_id),
                        "revision": rev.revision,
                    },
                }],
            },
        )
        parent_rev = await services.program_publisher.publish(parent_draft.program_id, "user:alice")
        parent_adm = await services.admissions.admit(
            AdmitExecutionRequest(
                tenant_id="default",
                principal_id="user:alice",
                program_id=parent_rev.program_id,
                program_revision=parent_rev.revision,
                work_limits=WorkLimits(max_children=0, max_depth=1),
                remote_execution=True,
            )
        )
        with pytest.raises(WorkLimitExceeded) as exc_info:
            await services.execution_runner.execute_local(
                parent_adm.execution_id,
                tenant_id="default",
                principal_id="user:alice",
                input_data={"name": "a.txt", "content_base64": "aGk="},
            )
        assert exc_info.value.dimension is WorkLimit.CHILDREN


@pytest.mark.asyncio
async def test_finish_step_preserves_lease_on_settle_error_and_approval_close_revokes(
    tmp_path: Path,
):
    """Failed settlement retains lease for recovery; approval close revokes synthetic session."""
    services_cm = compose_platform(_settings(tmp_path))
    async with services_cm as services:
        assert services.remote_dispatcher is not None and services.envelope_provider is not None
        assert services.budget_ledger is not None and services.attempt_gateway is not None
        draft = await services.program_publisher.create_draft(
            "user:alice",
            name="recovery-ordering",
            coordinator_key="lumora.graph@1",
            config={
                "entry_steps": ["s1"],
                "steps": [
                    {
                        "uid": "s1",
                        "binding": {
                            "kind": "operation",
                            "operation_key": "artifacts.store@1",
                            "config": {},
                            "approval_policy": "required",
                        },
                    }
                ],
            },
        )
        rev = await services.program_publisher.publish(draft.program_id, "user:alice")
        adm = await services.admissions.admit(
            AdmitExecutionRequest(
                tenant_id="default",
                principal_id="user:alice",
                program_id=rev.program_id,
                program_revision=rev.revision,
                budget_spec=ExecutionBudgetSpec(max_cost_microusd=10_000),
            )
        )
        ext = services.remote_dispatcher.external_steps

        # 1. Approval close revokes pending synthetic session so it disappears from active list.
        status, apr_id = await ext.ensure_step_approval(
            execution_id=adm.execution_id,
            call_key="apr_close#1",
            attempt=1,
            slot_path="steps[0].binding",
            operation_key="artifacts.store@1",
        )
        assert status == "pending" and apr_id is not None
        await ext.close_step_approval(
            execution_id=adm.execution_id,
            call_key="apr_close#1",
            attempt=1,
            slot_path="steps[0].binding",
            operation_key="artifacts.store@1",
            reason="workflow_cancelled",
        )
        pending_after = await services.attempt_gateway.list_approvals_for_execution(
            adm.execution_id,
            pending_only=True,
            admission_id=str(adm.admission_id),
            tenant_id=adm.tenant_id,
            principal_id=adm.principal_id,
        )
        assert pending_after == ()

        # 2. If finish_step fails during settlement, step lease remains intact for workflow cleanup.
        adm2 = await services.admissions.admit(
            AdmitExecutionRequest(
                tenant_id="default",
                principal_id="user:alice",
                program_id=rev.program_id,
                program_revision=rev.revision,
                budget_spec=ExecutionBudgetSpec(max_cost_microusd=10_000),
            )
        )
        ns, wf_id = "local", adm2.execution_id
        await services.envelope_provider.register_pending_workflow(
            namespace=ns,
            workflow_id=wf_id,
            registration=AttemptDispatchRegistration(
                execution_id=wf_id, admission_id=wf_id, call_key="coordinator", mint_envelope=False
            ),
        )
        await services.envelope_provider(
            AttemptOrigin(
                namespace=ns, workflow_id=wf_id, run_id="r-rec", generation="g-rec",
                attempt=1, activity_id=None, env_id=None,
            )
        )
        # Approve step first so begin_step succeeds.
        _, apr2 = await ext.ensure_step_approval(
            execution_id=wf_id, call_key="s1#1", attempt=1,
            slot_path="steps[0].binding", operation_key="artifacts.store@1",
        )
        assert apr2 is not None
        await services.attempt_gateway.resolve_approval_for_execution(
            wf_id,
            apr2,
            ApprovalDecision(approved=True, actor_id="user:alice", reason="ok"),
            admission_id=str(adm2.admission_id),
            tenant_id=adm2.tenant_id,
            principal_id=adm2.principal_id,
        )
        lease = await ext.begin_step(
            execution_id=wf_id, call_key="s1#1", attempt=1, slot_path="steps[0].binding",
            operation_key="artifacts.store@1", namespace=ns, workflow_id=wf_id,
            reserved_microusd=500, env_owner_workflow_id=wf_id, env_owner_name="ws",
        )
        # Simulate transient budget settlement failure during finish_step.
        orig_settle = services.budget_ledger.settle

        async def _boom_settle(*args: Any, **kwargs: Any) -> Any:
            raise RuntimeError("transient mongo write error")

        services.budget_ledger.settle = _boom_settle  # type: ignore[method-assign]
        with pytest.raises(RuntimeError, match="transient mongo write error"):
            await ext.finish_step(
                execution_id=wf_id, call_key="s1#1", attempt=1, lease_id=lease.lease_id,
                slot_path=lease.slot_path, namespace=ns, workflow_id=wf_id,
                succeeded=False, dispatch_phase=DispatchPhase.UNKNOWN,
                error_message="worker died", owns_ledger_key=lease.owns_ledger_key,
            )
        # Lease MUST still be discoverable! And cleanup propagates errors if still failing!
        remaining = await services.envelope_provider.list_steps_for_workflow(
            namespace=ns, workflow_id=wf_id
        )
        assert len(remaining) == 1
        with pytest.raises(RuntimeError, match="transient mongo write error"):
            await ext.complete_workflow_cleanup(
                namespace=ns, workflow_id=wf_id, succeeded=False, reason="cleanup"
            )
        # Once ledger recovers, workflow cleanup settles the RESERVED entry to HELD_OUTCOME_UNKNOWN!
        services.budget_ledger.settle = orig_settle  # type: ignore[method-assign]
        await ext.complete_workflow_cleanup(
            namespace=ns, workflow_id=wf_id, succeeded=False, reason="cleanup"
        )
        entry = await services.budget_ledger.get_entry(
            adm2.root_execution_id,
            LedgerEntryKey(execution_id=wf_id, call_key="s1#1", attempt=1),
        )
        assert entry is not None
        assert entry.status is LedgerEntryStatus.HELD_OUTCOME_UNKNOWN


@pytest.mark.asyncio
async def test_tracked_child_handle_persistence_failure_does_not_overwrite_with_failed():
    """TrackedChildHandle.result() must never catch COMPLETED persistence errors as FAILED."""
    recorded: list[StepOccurrenceStatus] = []

    class _FakeRunHandle:
        run_id = "child-run-1"

        async def result(self) -> dict[str, Any]:
            return {"ok": True}

        async def cancel(self) -> None:
            return None

    class _FakeRuntime:
        catalog = None

        async def record_child_finish(
            self, *, occurrence_key: str, call_key: str, status: StepOccurrenceStatus,
            child_execution_id: str, error_message: str | None = None,
        ) -> None:
            del occurrence_key, call_key, child_execution_id, error_message
            recorded.append(status)
            if status is StepOccurrenceStatus.COMPLETED:
                raise RuntimeError("occurrence store unavailable")

        def translate_child_error(self, exc: BaseException) -> BaseException:
            return exc

    handle = TrackedChildHandle(
        _FakeRunHandle(),  # type: ignore[arg-type]
        runtime=_FakeRuntime(),
        occ_key="sub",
        call_key="sub#1",
        adapter=None,
    )
    with pytest.raises(RuntimeError, match="occurrence store unavailable"):
        await handle.result()
    assert recorded == [StepOccurrenceStatus.COMPLETED]


def _build_reconcile_plugin() -> Plugin:
    class _RecIn(BaseModel):
        model_config = ConfigDict(extra="forbid")
        marker: str

    class _RecOut(BaseModel):
        model_config = ConfigDict(extra="forbid")
        reconciled_marker: str

    @contract("rec_test.contract@1", family="rec_test", title="Reconcile Test Contract")
    class _RecContract(Contract[_RecIn, _RecOut]):
        pass

    class _RecCfg(BaseModel):
        model_config = ConfigDict(extra="forbid")

    @operation_type(
        "rec_test.flaky_ws@1",
        implements=_RecContract,
        config=_RecCfg,
        effects=Effects.RECONCILABLE,
        mediation=Mediation.FULL,
        host_ports=(WorkspaceFiles,),
    )
    class _FlakyWorkspaceOp:
        @staticmethod
        async def execute(
            input_data: _RecIn, cfg: _RecCfg, deps: dict[str, Any], ctx: OperationContext,
            *, workspace: WorkspaceFiles,
        ) -> _RecOut:
            del cfg, deps, ctx
            await workspace.write_bytes("intent.txt", input_data.marker.encode("utf-8"))
            raise RuntimeError("simulated post-commit transport failure")

        @staticmethod
        async def reconcile(
            input_data: _RecIn, cfg: _RecCfg, deps: dict[str, Any], ctx: OperationContext,
            *, workspace: WorkspaceFiles,
        ) -> ReconcileResult:
            del cfg, deps, ctx
            found = (await workspace.read_bytes("intent.txt")).decode("utf-8")
            if found == input_data.marker:
                return ReconcileResult(
                    outcome=ReconcileOutcome.SUCCEEDED,
                    output={"reconciled_marker": found},
                    actual_cost_microusd=123,
                    actual_tokens=0,
                )
            return ReconcileResult(outcome=ReconcileOutcome.STILL_UNKNOWN, message="missing marker")

    return Plugin(
        key="rec_test", version="1.0.0", contracts=(_RecContract,), operations=(_FlakyWorkspaceOp,)
    )


@pytest.mark.asyncio
async def test_named_environment_reconcile_runs_inside_retained_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Named-env @op.reconcile executes inside the original retained EnvironmentTarget."""
    rec_plugin = _build_reconcile_plugin()
    orig_build = admitted_coordinator.build_v4_catalog

    def _patched_catalog() -> Catalog:
        cat = orig_build()
        cat.register_plugin(rec_plugin)
        cat.validate()
        return cat

    monkeypatch.setattr(admitted_coordinator, "build_v4_catalog", _patched_catalog)
    monkeypatch.setattr(receiver, "build_v4_catalog", lambda *_args, **_kw: _patched_catalog())

    async with AsyncExitStack() as stack:
        proxy_app = FastAPI()
        port = await stack.enter_async_context(serve_asgi_all_interfaces(proxy_app))
        gw_url = f"http://127.0.0.1:{port}"
        services = await stack.enter_async_context(
            compose_platform(_settings(tmp_path, gateway_url=gw_url))
        )
        services.catalog.register_plugin(rec_plugin)
        services.catalog.validate()
        proxy_app.mount(
            "/",
            create_app(
                authenticate=services.authenticate,
                attempt_gateway=services.attempt_gateway,
                admissions=services.admissions,
            ),
        )
        assert services.remote_dispatcher is not None and services.envelope_provider is not None
        assert services.budget_ledger is not None
        draft = await services.program_publisher.create_draft(
            "user:alice", name="named-env-reconcile-prog", coordinator_key="lumora.graph@1",
            config={
                "environments": {
                    "ws": OwnedEnvironmentSpec(profile="k8s-sandbox").model_dump(mode="json")
                },
                "entry_steps": ["commit"],
                "steps": [{
                    "uid": "commit",
                    "binding": {
                        "kind": "operation", "operation_key": "rec_test.flaky_ws@1",
                        "config": {}, "environment": "ws",
                        "retry_policy": RetryPolicy(max_attempts=1).model_dump(mode="json"),
                    },
                }],
            },
        )
        rev = await services.program_publisher.publish(draft.program_id, "user:alice")
        adm = await services.admissions.admit(
            AdmitExecutionRequest(
                tenant_id="default", principal_id="user:alice",
                program_id=rev.program_id, program_revision=rev.revision,
                budget_spec=ExecutionBudgetSpec(max_cost_microusd=5_000),
            )
        )
        ext, ns, wf_id = services.remote_dispatcher.external_steps, "local", adm.execution_id
        await services.envelope_provider.register_pending_workflow(
            namespace=ns, workflow_id=wf_id,
            registration=AttemptDispatchRegistration(
                execution_id=wf_id, admission_id=wf_id, call_key="coordinator", mint_envelope=False
            ),
        )
        await services.envelope_provider(
            AttemptOrigin(
                namespace=ns, workflow_id=wf_id, run_id="r-r1", generation="g-r1",
                attempt=1, activity_id=None, env_id=None,
            )
        )
        step_lease = await ext.begin_step(
            execution_id=wf_id, call_key="commit#1", attempt=1, slot_path="steps[0].binding",
            operation_key="rec_test.flaky_ws@1", namespace=ns, workflow_id=wf_id,
            reserved_microusd=1000, env_owner_workflow_id=wf_id, env_owner_name="ws",
            gateway_url=gw_url,
        )
        await ext.finish_step(
            execution_id=wf_id, call_key="commit#1", attempt=1, lease_id=step_lease.lease_id,
            slot_path=step_lease.slot_path, namespace=ns, workflow_id=wf_id,
            succeeded=False, dispatch_phase=DispatchPhase.UNKNOWN,
            error_message="post-commit drop", owns_ledger_key=step_lease.owns_ledger_key,
        )
        ws_root = Path(tempfile.gettempdir()) / "lumora-workspaces"
        await LocalWorkspaceFiles(ws_root, adm.root_execution_id).write_bytes(
            "intent.txt", b"intent-42"
        )
        expected_env = environment_key(EnvironmentRef(owner_id="g-r1", binding=("ws",)))
        captured_targets: list[Any] = []
        worker_exec = BoundWorkerExecutor(
            WorkerRuntimeServices(
                remote_dispatcher=services.remote_dispatcher,
                envelope_provider=services.envelope_provider,
                profile_registry=None,  # type: ignore[arg-type]
                profile_resolver=None,  # type: ignore[arg-type]
                gateway=services.attempt_gateway,  # type: ignore[arg-type]
                blob_store=None,  # type: ignore[arg-type]
                gateway_url=gw_url, loop=asyncio.get_running_loop(), catalog=services.catalog,
            )
        )

        class _RecOps:
            run_id = wf_id

            async def execute(self, request: Any, target: Any = None) -> InvocationOutcome:
                captured_targets.append(target)
                if isinstance(target, EnvironmentTarget):
                    with pytest.raises(GatewayAccessDeniedError):
                        await services.envelope_provider(
                            AttemptOrigin(
                                namespace=ns, workflow_id=wf_id, run_id="r-r1", generation="g-r1",
                                attempt=1, activity_id="reconcile-act-1", env_id="other-env",
                            )
                        )
                    rec_bytes = await services.envelope_provider(
                        AttemptOrigin(
                            namespace=ns, workflow_id=wf_id, run_id="r-r1", generation="g-r1",
                            attempt=1, activity_id="reconcile-act-1", env_id=expected_env,
                        )
                    )
                    assert rec_bytes is not None
                    with bind_attempt_envelope(rec_bytes):
                        val = await receiver.reconcile_zero_vault_from_run_engine(
                            **dict(request.kwargs)
                        )
                    return InvocationOutcome.from_value(val)
                return await worker_exec.invoke(request)

        try:
            rec_out = await run_named_env_reconcile(
                _RecOps(),  # type: ignore[arg-type]
                env_lock=asyncio.Lock(), admission_id=adm.execution_id, execution_id=wf_id,
                owner_id=adm.program_owner_id, namespace=ns, gateway_url=gw_url,
                budget_scope_ids=list(adm.budget.scope_ids) if adm.budget else [],
                binding=OperationBinding(
                    operation_key="rec_test.flaky_ws@1", config={}, environment="ws"
                ),
                call_key="commit#1", occ_key="commit", qualified_slot="steps[0].binding",
                attempt=1, input_data={"marker": "intent-42"}, env_name="ws",
                owner_wf=wf_id, owner_env="ws",
            )
        finally:
            worker_exec.clean()

        assert EnvironmentTarget(name="ws") in captured_targets
        assert rec_out.outcome is ReconcileOutcome.SUCCEEDED
        assert rec_out.output == {"reconciled_marker": "intent-42"}
        settled = await services.budget_ledger.get_entry(
            adm.root_execution_id,
            LedgerEntryKey(execution_id=wf_id, call_key="commit#1", attempt=1),
        )
        assert settled is not None
        assert settled.status is LedgerEntryStatus.SETTLED_RECONCILED
        assert settled.settled_microusd == 123
        await ext.complete_workflow_cleanup(
            namespace=ns, workflow_id=wf_id, succeeded=True, reason="reconcile_done"
        )
