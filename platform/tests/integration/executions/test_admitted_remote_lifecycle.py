"""Integration regressions for unified admitted runtime, RE-09b leases, B-02/B-04 & RE-11."""

import base64
from contextlib import AsyncExitStack
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from pydantic import JsonValue, SecretStr
from runengine.adapters.coordination.config import LocalHostConfig
from runengine.invocation.config import K8sRunnerConfig, ThreadRunnerConfig
from runengine.invocation.envelope import AttemptOrigin
from support.admitted_lifecycle_fixtures import (
    DUAL_SLOT_PLUGIN,
    RecordingProgramLauncher,
    build_catalog_with_dual_slot,
)

from lumora.admissions import (
    AdmitExecution,
    AdmitExecutionRequest,
    AdmittedExecutionRunner,
    InMemoryAdmissionStore,
)
from lumora.admissions.models import build_admission_record, derive_admission_id
from lumora.api.app import create_app
from lumora.bootstrap import admitted_coordinator
from lumora.bootstrap.platform import compose_platform
from lumora.bootstrap.settings.platform_settings import (
    AuthenticationKind,
    PlatformSettings,
    StorageKind,
)
from lumora.budgets import (
    BudgetDimension,
    BudgetExceededError,
    BudgetExhaustionMode,
    ExecutionBudgetSpec,
    InMemoryBudgetLedger,
    LedgerEntryKey,
    LedgerEntryStatus,
)
from lumora.connections.models import PinnedConnectionGrant
from lumora.executions.gateway import (
    GatewayConflictError,
    GatewayPolicyDeniedError,
    decode_attempt_envelope,
)
from lumora.executions.gateway.adapters.dispatch_store import (
    AttemptDispatchRegistration,
    InMemoryAttemptDispatchStore,
)
from lumora.executions.gateway.adapters.step_closure import classify_settlement_phase
from lumora.operations import ExecutionPlacement, OperationInvoker
from lumora.programs.revisions.publisher import ProgramPublishService
from lumora.programs.store import InMemoryProgramStore
from lumora.resources.store import InMemoryResourceStore
from lumora.sdk import ApprovalDecision, DispatchPhase, PrincipalMode

from .conftest import serve_asgi_all_interfaces

pytestmark = pytest.mark.integration


async def _mount_platform(
    stack: AsyncExitStack, tmp_path: Path, *, default_execution_profile: str = "trusted-worker"
):
    proxy_app = FastAPI()
    port = await stack.enter_async_context(serve_asgi_all_interfaces(proxy_app))
    settings = PlatformSettings(
        host=LocalHostConfig(default_target=ThreadRunnerConfig()),
        storage=StorageKind.MEMORY,
        authentication=AuthenticationKind.DEVELOPMENT,
        development_user="alice",
        attempt_token_signing_key=SecretStr("admitted-lifecycle-key-32bytes!!"),
        attempt_gateway_url=f"http://127.0.0.1:{port}",
        artifact_directory=tmp_path / "artifacts",
        execution_profiles={
            "trusted-worker": ThreadRunnerConfig(),
            "k8s-sandbox": K8sRunnerConfig(image="lumora-receiver:v4-m8", namespace="lumora-test"),
        },
        default_execution_profile=default_execution_profile,
    )
    services = await stack.enter_async_context(compose_platform(settings))
    proxy_app.mount(
        "/",
        create_app(
            authenticate=services.authenticate,
            catalog=services.catalog,
            admissions=services.admissions,
            attempt_gateway=services.attempt_gateway,
        ),
    )
    return services


async def _publish_store_program(
    services: Any, *, name: str, namespace: str, approval_policy: str = "none"
):
    graph: dict[str, JsonValue] = {
        "entry_steps": ["store"],
        "steps": [
            {
                "uid": "store",
                "binding": {
                    "kind": "operation",
                    "operation_key": "artifacts.store@1",
                    "config": {"namespace": namespace},
                    "approval_policy": approval_policy,
                    "placement_profile": "trusted-worker",
                },
                "input_mapping": {"name": "input.name", "content_base64": "input.content_base64"},
            }
        ],
        "output_mapping": {"sha": "results.store.sha256"},
    }
    draft = await services.program_publisher.create_draft(
        "user:alice", name=name, coordinator_key="lumora.graph@1", config=graph
    )
    return await services.program_publisher.publish(draft.program_id, "user:alice")


@pytest.mark.asyncio
async def test_remote_admission_with_connection_grants_and_sandboxed_default_profile(
    tmp_path: Path,
):
    """Remote admission with Connection grants launches cleanly even with sandboxed default."""
    async with AsyncExitStack() as stack:
        services = await _mount_platform(stack, tmp_path, default_execution_profile="k8s-sandbox")
        rev = await _publish_store_program(services, name="sandbox-default-prog", namespace="ns1")
        adm = await services.admissions.admit(
            AdmitExecutionRequest(
                tenant_id="default", principal_id="user:alice",
                program_id=rev.program_id, program_revision=rev.revision,
                placement=ExecutionPlacement.TRUSTED, remote_execution=True,
                budget_spec=ExecutionBudgetSpec(max_cost_microusd=50_000, max_wall_seconds=60),
            )
        )
        payload = {
            "name": "grant.txt",
            "content_base64": base64.b64encode(b"remote-grant-ok").decode("ascii"),
        }
        res = await services.execution_runner.execute_local(
            adm.execution_id, tenant_id="default", principal_id="user:alice",
            input_data=payload, remote_execution=True,
        )
        assert res.runtime is None
        assert isinstance(res.output, dict) and len(res.output["output"]["sha"]) == 64

        # Remote admission carrying a PinnedConnectionGrant routes to launcher BEFORE local
        # ConnectionTokenPort preparation (which would fail S-04 for remote grants).
        prog_store, res_store = InMemoryProgramStore(), InMemoryResourceStore()
        publisher = ProgramPublishService(services.catalog, prog_store, res_store)
        draft = await publisher.create_draft(
            "user:alice", name="conn-grant-prog", coordinator_key="lumora.graph@1",
            config={
                "entry_steps": ["s1"],
                "steps": [{
                    "uid": "s1",
                    "binding": {
                        "kind": "operation", "operation_key": "artifacts.store@1",
                        "config": {"namespace": "g"},
                    },
                }],
            },
        )
        local_rev = await publisher.publish(draft.program_id, "user:alice")
        adm_store, budgets = InMemoryAdmissionStore(), InMemoryBudgetLedger()
        admit_svc = AdmitExecution(
            catalog=services.catalog, program_store=prog_store, resource_store=res_store,
            admission_store=adm_store, budget_ledger=budgets,
        )
        base_rec = await admit_svc.admit(
            AdmitExecutionRequest(
                tenant_id="default", principal_id="user:alice",
                program_id=local_rev.program_id, program_revision=local_rev.revision,
                placement=ExecutionPlacement.SANDBOXED, remote_execution=True,
                budget_spec=ExecutionBudgetSpec(max_cost_microusd=50_000, max_wall_seconds=60),
            )
        )
        grant = PinnedConnectionGrant(
            resource_id=local_rev.program_id, provider_key="jira",
            principal_mode=PrincipalMode.OWNER, principal_id="user:alice",
            connection_id=local_rev.program_id, grant_version=1, scopes=("read:jira-work",),
        )
        granted_exec_id = f"{base_rec.execution_id}-granted"
        req = AdmitExecutionRequest(
            tenant_id=base_rec.tenant_id, principal_id=base_rec.principal_id,
            program_id=base_rec.program_id, program_revision=base_rec.program_revision,
            placement=ExecutionPlacement.SANDBOXED, remote_execution=True,
            execution_id=granted_exec_id,
            budget_spec=ExecutionBudgetSpec(max_cost_microusd=50_000, max_wall_seconds=60),
        )
        granted_rec = build_admission_record(
            request=req, admission_id=derive_admission_id(granted_exec_id),
            root_execution_id=granted_exec_id, execution_id=granted_exec_id,
            program_owner_id=base_rec.program_owner_id, manifest_digest=base_rec.manifest_digest,
            policy_digest=base_rec.policy_digest, grants=(grant,), budget_chain=base_rec.budget,
            work_limits=base_rec.work_limits, fingerprint=base_rec.request_fingerprint,
            admitted_at_epoch_ms=base_rec.admitted_at_epoch_ms,
        )
        await adm_store.create(granted_rec)
        launcher = RecordingProgramLauncher()
        runner = AdmittedExecutionRunner(
            admissions=admit_svc, catalog=services.catalog, program_store=prog_store,
            resource_store=res_store, invoker=OperationInvoker(services.catalog, res_store),
            budget_ledger=budgets, program_launcher=launcher,
        )
        launch_res = await runner.execute_local(
            granted_exec_id, tenant_id="default", principal_id="user:alice",
            input_data=payload, remote_execution=True,
        )
        assert launcher.launched_execution_ids == [granted_exec_id]
        assert launch_res.runtime is None and launch_res.output == {"launched": granted_exec_id}


@pytest.mark.asyncio
async def test_re09b_concurrent_envs_and_lost_race_token_revocation():
    """Independent envs run concurrently by env_id; lost race never falls through to workflow."""
    store = InMemoryAttemptDispatchStore()
    wf_reg = AttemptDispatchRegistration(
        execution_id="exec-1", call_key="coordinator", mint_envelope=False
    )
    await store.register_pending_workflow(
        namespace="local", workflow_id="wf-conc-1", registration=wf_reg
    )
    await store.resolve_origin(
        AttemptOrigin(
            namespace="local", workflow_id="wf-conc-1", run_id="r-1",
            generation="gen-1", attempt=1, activity_id="1", env_id=None,
        )
    )
    reg_a = AttemptDispatchRegistration(
        execution_id="exec-1", call_key="a#1", operation_key="artifacts.store@1", mint_envelope=True
    )
    reg_b = AttemptDispatchRegistration(
        execution_id="exec-1", call_key="b#1", operation_key="artifacts.store@1", mint_envelope=True
    )
    await store.register_pending_step(
        namespace="local", workflow_id="wf-conc-1", lease_id="a#1#a1",
        registration=reg_a, env_id="env-a",
    )
    await store.register_pending_step(
        namespace="local", workflow_id="wf-conc-1", lease_id="b#1#a1",
        registration=reg_b, env_id="env-b",
    )
    lease_a = await store.resolve_origin(
        AttemptOrigin(
            namespace="local", workflow_id="wf-conc-1", run_id="r-1",
            generation="gen-1", attempt=1, activity_id="2", env_id="env-a",
        )
    )
    lease_b = await store.resolve_origin(
        AttemptOrigin(
            namespace="local", workflow_id="wf-conc-1", run_id="r-1",
            generation="gen-1", attempt=1, activity_id="3", env_id="env-b",
        )
    )
    assert lease_a.lease_id == "a#1#a1" and lease_b.lease_id == "b#1#a1"
    assert await store.record_minted_token(lease_a, "tok-a") is True
    assert await store.record_minted_token(lease_b, "tok-b") is True

    await store.pop_step(namespace="local", workflow_id="wf-conc-1", lease_id="a#1#a1")
    assert await store.record_minted_token(lease_a, "tok-late-race") is False
    assert (
        await store.last_token_id_for_workflow(namespace="local", workflow_id="wf-conc-1") is None
    )
    assert await store.last_token_id_for_step(
        namespace="local", workflow_id="wf-conc-1", lease_id="a#1#a1"
    ) is None
    assert await store.last_token_id_for_step(
        namespace="local", workflow_id="wf-conc-1", lease_id="b#1#a1"
    ) == "tok-b"


@pytest.mark.asyncio
async def test_sibling_child_runs_inline_child_and_python_multi_slot_coordinator(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Sibling child runs get separate lineages; inline children & multi-slot Python resolve."""
    monkeypatch.setattr(admitted_coordinator, "build_v4_catalog", build_catalog_with_dual_slot)
    async with AsyncExitStack() as stack:
        services = await _mount_platform(stack, tmp_path)
        child_rev = await _publish_store_program(
            services, name="reused-child", namespace="sibling-child-ns"
        )
        inline_cfg: dict[str, JsonValue] = {
            "entry_steps": ["inner_store"],
            "steps": [{
                "uid": "inner_store",
                "binding": {
                    "kind": "operation", "operation_key": "artifacts.store@1",
                    "config": {"namespace": "inline-child-ns"},
                    "placement_profile": "trusted-worker",
                },
                "input_mapping": {"name": "input.name", "content_base64": "input.content_base64"},
            }],
            "output_mapping": {"sha": "results.inner_store.sha256"},
        }
        parent_cfg: dict[str, JsonValue] = {
            "entry_steps": ["child_one"],
            "steps": [
                {
                    "uid": "child_one",
                    "binding": {
                        "kind": "program", "program_id": str(child_rev.program_id),
                        "revision": child_rev.revision,
                    },
                    "input_mapping": {
                        "name": "input.name1", "content_base64": "input.content_base64"
                    },
                },
                {
                    "uid": "child_two",
                    "binding": {
                        "kind": "program", "program_id": str(child_rev.program_id),
                        "revision": child_rev.revision,
                    },
                    "input_mapping": {
                        "name": "input.name2", "content_base64": "input.content_base64"
                    },
                },
                {
                    "uid": "inline_step",
                    "binding": {
                        "kind": "program", "inline_coordinator_key": "lumora.graph@1",
                        "inline_config": inline_cfg,
                    },
                    "input_mapping": {
                        "name": "input.name3", "content_base64": "input.content_base64"
                    },
                },
            ],
            "edges": [
                {"source": "child_one", "target": "child_two"},
                {"source": "child_two", "target": "inline_step"},
            ],
            "output_mapping": {
                "sha1": "results.child_one.output.sha",
                "sha2": "results.child_two.output.sha",
                "sha3": "results.inline_step.output.sha",
            },
        }
        p_draft = await services.program_publisher.create_draft(
            "user:alice", name="parent-siblings-inline", coordinator_key="lumora.graph@1",
            config=parent_cfg,
        )
        p_rev = await services.program_publisher.publish(p_draft.program_id, "user:alice")
        adm = await services.admissions.admit(
            AdmitExecutionRequest(
                tenant_id="default", principal_id="user:alice",
                program_id=p_rev.program_id, program_revision=p_rev.revision,
                placement=ExecutionPlacement.TRUSTED, remote_execution=True,
                budget_spec=ExecutionBudgetSpec(max_cost_microusd=50_000, max_wall_seconds=60),
            )
        )
        res = await services.execution_runner.execute_local(
            adm.execution_id, tenant_id="default", principal_id="user:alice",
            input_data={
                "name1": "one.txt", "name2": "two.txt", "name3": "three.txt",
                "content_base64": base64.b64encode(b"sibling-inline-ok").decode("ascii"),
            },
            remote_execution=True,
        )
        assert isinstance(res.output, dict)
        out = res.output["output"]
        assert len(out["sha1"]) == 64 and len(out["sha2"]) == 64 and len(out["sha3"]) == 64

        services.catalog.register_plugin(DUAL_SLOT_PLUGIN)
        services.catalog.validate()
        py_draft = await services.program_publisher.create_draft(
            "user:alice", name="dual-slot-py", coordinator_key="test.dual_slot@1",
            config={
                "first": {
                    "kind": "operation", "operation_key": "artifacts.store@1",
                    "config": {"namespace": "py-slot-first"}, "placement_profile": "trusted-worker",
                },
                "second": {
                    "kind": "operation", "operation_key": "artifacts.store@1",
                    "config": {"namespace": "py-slot-second"},
                    "placement_profile": "trusted-worker",
                },
            },
        )
        py_rev = await services.program_publisher.publish(py_draft.program_id, "user:alice")
        py_adm = await services.admissions.admit(
            AdmitExecutionRequest(
                tenant_id="default", principal_id="user:alice",
                program_id=py_rev.program_id, program_revision=py_rev.revision,
                placement=ExecutionPlacement.TRUSTED, remote_execution=True,
                budget_spec=ExecutionBudgetSpec(max_cost_microusd=50_000, max_wall_seconds=60),
            )
        )
        py_res = await services.execution_runner.execute_local(
            py_adm.execution_id, tenant_id="default", principal_id="user:alice",
            input_data={
                "name": "py.txt",
                "content_base64": base64.b64encode(b"dual-slot-py-ok").decode("ascii"),
            },
            remote_execution=True,
        )
        assert isinstance(py_res.output, dict)
        assert len(py_res.output["first_sha"]) == 64 and len(py_res.output["second_sha"]) == 64


@pytest.mark.asyncio
async def test_attempt_scoped_approval_non_reuse_and_terminal_denial(tmp_path: Path):
    """Approval is strictly bound to attempt; denying attempt 2 stays terminal."""
    async with AsyncExitStack() as stack:
        services = await _mount_platform(stack, tmp_path)
        rev = await _publish_store_program(
            services, name="approval-attempt-scope", namespace="appr-ns", approval_policy="required"
        )
        adm = await services.admissions.admit(
            AdmitExecutionRequest(
                tenant_id="default", principal_id="user:alice",
                program_id=rev.program_id, program_revision=rev.revision,
                placement=ExecutionPlacement.TRUSTED, remote_execution=True,
                budget_spec=ExecutionBudgetSpec(max_cost_microusd=50_000, max_wall_seconds=60),
            )
        )
        ext = services.remote_dispatcher.external_steps
        st1, _ = await ext.ensure_step_approval(
            execution_id=adm.execution_id, call_key="s1#1", attempt=1,
            slot_path="steps[0].binding", operation_key="artifacts.store@1",
        )
        assert st1 == "pending"
        pending1 = await services.attempt_gateway.list_approvals_for_execution(
            adm.execution_id, pending_only=True
        )
        await services.attempt_gateway.resolve_approval_for_execution(
            adm.execution_id, pending1[0].approval_id,
            ApprovalDecision(approved=True, actor_id="user:alice", reason="attempt-1-ok"),
        )
        with pytest.raises(GatewayPolicyDeniedError, match="attempt 2"):
            await ext.begin_step(
                execution_id=adm.execution_id, call_key="s1#1", attempt=2,
                slot_path="steps[0].binding", operation_key="artifacts.store@1",
                namespace="local", workflow_id=adm.execution_id,
            )
        st2, _ = await ext.ensure_step_approval(
            execution_id=adm.execution_id, call_key="s1#1", attempt=2,
            slot_path="steps[0].binding", operation_key="artifacts.store@1",
        )
        assert st2 == "pending"
        pending2 = await services.attempt_gateway.list_approvals_for_execution(
            adm.execution_id, pending_only=True
        )
        await services.attempt_gateway.resolve_approval_for_execution(
            adm.execution_id, pending2[0].approval_id,
            ApprovalDecision(approved=False, actor_id="user:alice", reason="denied-attempt-2"),
        )
        assert (
            await ext.ensure_step_approval(
                execution_id=adm.execution_id, call_key="s1#1", attempt=2,
                slot_path="steps[0].binding", operation_key="artifacts.store@1",
            )
        ) == ("denied", "denied-attempt-2")
        assert (
            await ext.poll_step_approval(
                execution_id=adm.execution_id, call_key="s1#1", attempt=2,
                slot_path="steps[0].binding", operation_key="artifacts.store@1", wait_seconds=0.1,
            )
        ) == ("denied", "denied-attempt-2")


@pytest.mark.asyncio
async def test_child_budget_cap_retry_fence_b04_and_begin_compensation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Verify narrowed child budget cap, retryable attempt fence, B-04 UNKNOWN & compensation."""
    monkeypatch.setattr(admitted_coordinator, "build_v4_catalog", build_catalog_with_dual_slot)
    assert (
        classify_settlement_phase(
            succeeded=False, cancelled=False, token_id=None, dispatch_phase=DispatchPhase.UNKNOWN
        )
        is DispatchPhase.UNKNOWN
    )
    async with AsyncExitStack() as stack:
        services = await _mount_platform(stack, tmp_path)
        services.catalog.register_plugin(DUAL_SLOT_PLUGIN)
        services.catalog.validate()
        child_rev = await _publish_store_program(
            services, name="capped-child", namespace="capped-ns"
        )
        p_draft = await services.program_publisher.create_draft(
            "user:alice", name="parent-capped", coordinator_key="test.capped_child@1",
            config={
                "child": {
                    "kind": "program", "program_id": str(child_rev.program_id),
                    "revision": child_rev.revision,
                },
                "cap_microusd": 0,
            },
        )
        p_rev = await services.program_publisher.publish(p_draft.program_id, "user:alice")
        adm = await services.admissions.admit(
            AdmitExecutionRequest(
                tenant_id="default", principal_id="user:alice",
                program_id=p_rev.program_id, program_revision=p_rev.revision,
                placement=ExecutionPlacement.TRUSTED, remote_execution=True,
                budget_spec=ExecutionBudgetSpec(
                    max_cost_microusd=50_000, max_wall_seconds=60,
                    exhaustion_mode=BudgetExhaustionMode.FAIL_FAST,
                ),
            )
        )
        with pytest.raises(BudgetExceededError) as exc_info:
            await services.execution_runner.execute_local(
                adm.execution_id, tenant_id="default", principal_id="user:alice",
                input_data={
                    "name": "cap.txt",
                    "content_base64": base64.b64encode(b"cap").decode("ascii"),
                },
                remote_execution=True,
            )
        assert exc_info.value.dimension is BudgetDimension.COST_MICROUSD
        assert exc_info.value.exhaustion_mode is BudgetExhaustionMode.FAIL_FAST

        adm2 = await services.admissions.admit(
            AdmitExecutionRequest(
                tenant_id="default", principal_id="user:alice",
                program_id=child_rev.program_id, program_revision=child_rev.revision,
                placement=ExecutionPlacement.TRUSTED, remote_execution=True,
                budget_spec=ExecutionBudgetSpec(max_cost_microusd=50_000, max_wall_seconds=60),
            )
        )
        gw = services.attempt_gateway
        assert adm2.budget is not None
        for attempt_num in (1, 2, 3):
            await services.budget_ledger.reserve(
                adm2.root_execution_id,
                LedgerEntryKey(
                    execution_id=adm2.execution_id, call_key="retry#1", attempt=attempt_num
                ),
                adm2.budget.scope_ids,
                estimated_cost_microusd=1,
            )
        raw1, claims1 = await gw.mint_attempt_envelope(
            execution_id=adm2.execution_id, call_key="retry#1", attempt=1,
            operation_key="artifacts.store@1",
        )
        await gw.authenticate(decode_attempt_envelope(raw1).attempt_token.get_secret_value())
        await gw.complete_attempt(claims1.token_id, mark_terminal=False)
        raw2, claims2 = await gw.mint_attempt_envelope(
            execution_id=adm2.execution_id, call_key="retry#1", attempt=2,
            operation_key="artifacts.store@1",
        )
        _, _, sess2 = await gw.authenticate(
            decode_attempt_envelope(raw2).attempt_token.get_secret_value()
        )
        assert claims2.attempt == 2 and sess2 is not None
        await gw.close_attempt_lineage(execution_id=adm2.execution_id, call_key="retry#1")
        with pytest.raises(GatewayConflictError, match="terminal"):
            await gw.mint_attempt_envelope(
                execution_id=adm2.execution_id, call_key="retry#1", attempt=3,
                operation_key="artifacts.store@1",
            )

        ext = services.remote_dispatcher.external_steps
        assert services.envelope_provider is not None
        await services.envelope_provider.register_pending_workflow(
            namespace="local",
            workflow_id=adm2.execution_id,
            registration=AttemptDispatchRegistration(
                execution_id=adm2.execution_id, admission_id=adm2.execution_id,
                call_key="coordinator", mint_envelope=False,
            ),
        )
        await services.envelope_provider(
            AttemptOrigin(
                namespace="local", workflow_id=adm2.execution_id, run_id="r-comp",
                generation="g-comp", attempt=1, activity_id=None, env_id=None,
            )
        )
        await ext.begin_step(
            execution_id=adm2.execution_id, call_key="comp#1", attempt=1,
            slot_path="steps[0].binding", operation_key="artifacts.store@1",
            namespace="local", workflow_id=adm2.execution_id, reserved_microusd=100,
            env_owner_workflow_id=adm2.execution_id, env_owner_name="ws",
        )
        with pytest.raises(Exception):
            await ext.begin_step(
                execution_id=adm2.execution_id, call_key="comp#2", attempt=1,
                slot_path="steps[0].binding", operation_key="artifacts.store@1",
                namespace="local", workflow_id=adm2.execution_id, reserved_microusd=200,
                env_owner_workflow_id="missing-owner-wf", env_owner_name="ws",
            )
        comp_entry = await services.budget_ledger.get_entry(
            adm2.root_execution_id,
            LedgerEntryKey(execution_id=adm2.execution_id, call_key="comp#2", attempt=1),
        )
        assert comp_entry is not None
        assert comp_entry.status is LedgerEntryStatus.RELEASED_PRE_DISPATCH
