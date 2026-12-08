"""Integration tests for unified RunEngineProgramRuntime, RE-09b leases, RE-11 & Step 2 fixes."""

import asyncio
import base64
from contextlib import AsyncExitStack
from pathlib import Path

import pytest
from fastapi import FastAPI
from pydantic import SecretStr
from runengine.adapters.coordination.config import LocalHostConfig
from runengine.invocation.config import K8sRunnerConfig, ThreadRunnerConfig
from runengine.invocation.envelope import AttemptOrigin
from runengine.invocation.environments import EnvironmentRef, environment_key
from runengine.invocation.errors import InvocationContractError

from lumora.admissions import AdmitExecutionRequest
from lumora.admissions.memory import InMemoryAdmissionStore
from lumora.api.app import create_app
from lumora.bootstrap import admitted_coordinator
from lumora.bootstrap.platform import compose_platform
from lumora.bootstrap.settings.platform_settings import (
    AuthenticationKind,
    PlatformSettings,
    StorageKind,
)
from lumora.bootstrap.worker import compose_worker
from lumora.budgets import ExecutionBudgetSpec, LedgerEntryKey, LedgerEntryStatus
from lumora.executions.domain.profile_access import (
    OwnerProfileRule,
    ProfileAccessPolicy,
    ProfileGrant,
)
from lumora.executions.gateway import GatewayAccessDeniedError
from lumora.executions.gateway.adapters.dispatch_store import (
    AttemptDispatchRegistration,
    InMemoryAttemptDispatchStore,
)
from lumora.executions.gateway.adapters.profile_resolver import LumoraProfileResolver
from lumora.operations import ExecutionPlacement
from lumora.programs.occurrences import StepOccurrenceStatus
from lumora.sdk import ApprovalDecision, DispatchPhase
from lumora.services.identity.domain import Identity

from .conftest import serve_asgi_all_interfaces

pytestmark = pytest.mark.integration


def _make_settings(
    tmp_path: Path,
    *,
    access_policy: ProfileAccessPolicy | None = None,
    cron_poll_interval_seconds: float = 0.0,
) -> PlatformSettings:
    return PlatformSettings(
        host=LocalHostConfig(default_target=ThreadRunnerConfig()),
        storage=StorageKind.MEMORY,
        authentication=AuthenticationKind.DEVELOPMENT,
        development_user="alice",
        attempt_token_signing_key=SecretStr("step2-unified-signing-key-32byte!"),
        artifact_directory=tmp_path / "artifacts",
        cron_poll_interval_seconds=cron_poll_interval_seconds,
        execution_profiles={
            "trusted-worker": ThreadRunnerConfig(),
            "k8s-sandbox": K8sRunnerConfig(image="lumora-receiver:v4-m8", namespace="lumora-test"),
        },
        default_execution_profile="trusted-worker",
        profile_access=access_policy,
    )


async def _admit_single_op_program(
    services,
    *,
    name: str,
    operation_key: str = "artifacts.store@1",
    config: dict | None = None,
    approval_policy: str = "none",
    placement_profile: str | None = None,
    placement: ExecutionPlacement = ExecutionPlacement.TRUSTED,
    max_cost_microusd: int = 50_000,
    max_wall_seconds: int = 60,
):
    binding = {
        "kind": "operation",
        "operation_key": operation_key,
        "config": dict(config or {"namespace": "step2"}),
        "approval_policy": approval_policy,
    }
    if placement_profile is not None:
        binding["placement_profile"] = placement_profile
    graph_cfg = {
        "entry_steps": ["s1"],
        "steps": [
            {
                "uid": "s1",
                "binding": binding,
                "input_mapping": {
                    "name": "input.name",
                    "content_base64": "input.content_base64",
                },
            }
        ],
    }
    draft = await services.program_publisher.create_draft(
        "user:alice", name=name, coordinator_key="lumora.graph@1", config=graph_cfg
    )
    rev = await services.program_publisher.publish(draft.program_id, "user:alice")
    return await services.admissions.admit(
        AdmitExecutionRequest(
            tenant_id="default",
            principal_id="user:alice",
            program_id=rev.program_id,
            program_revision=rev.revision,
            placement=placement,
            remote_execution=(placement is ExecutionPlacement.SANDBOXED),
            budget_spec=ExecutionBudgetSpec(
                max_cost_microusd=max_cost_microusd, max_wall_seconds=max_wall_seconds
            ),
        )
    )


@pytest.mark.asyncio
async def test_re09b_step_lease_fencing_and_re11_profile_resolver_authorization(tmp_path: Path):
    """Verify RE-09b activity_id step-lease pinning and RE-11 worker-side profile authorization."""
    assert not hasattr(admitted_coordinator, "_AdmittedCoordinatorRuntime")
    assert not hasattr(admitted_coordinator, "run_named_env_step_child")

    policy = ProfileAccessPolicy(
        default=ProfileGrant(profiles=("trusted-worker",), default_profile="trusted-worker"),
        owners=(
            OwnerProfileRule(
                owner=Identity.user("alice"),
                grant=ProfileGrant(
                    profiles=("trusted-worker", "k8s-sandbox"), default_profile="trusted-worker"
                ),
            ),
        ),
    )
    settings = _make_settings(tmp_path, access_policy=policy)
    async with compose_platform(settings) as services:
        assert services.envelope_provider is not None
        assert services.remote_dispatcher is not None
        assert services.admissions is not None
        assert services.budget_ledger is not None
        adm = await _admit_single_op_program(services, name="re09b-lease-prog")
        wf_id = adm.execution_id
        ns = "local"
        await services.envelope_provider.register_pending_workflow(
            namespace=ns,
            workflow_id=wf_id,
            registration=AttemptDispatchRegistration(
                execution_id=adm.execution_id, call_key="coordinator", mint_envelope=False
            ),
        )
        # Worker-local helper activity (env_id=None) claims workflow fence & mints NO envelope.
        helper_origin = AttemptOrigin(
            namespace=ns, workflow_id=wf_id, run_id="r-1", generation="g-1",
            attempt=1, activity_id="1", env_id=None,
        )
        assert await services.envelope_provider(helper_origin) is None

        # RE-11 LumoraProfileResolver authorizes owner strictly from verified AttemptOrigin.
        async with compose_worker(settings) as worker_services:
            dispatch_store = InMemoryAttemptDispatchStore()
            adm_store = InMemoryAdmissionStore()
            await adm_store.create(adm)
            await dispatch_store.register_pending_workflow(
                namespace=ns,
                workflow_id=wf_id,
                registration=AttemptDispatchRegistration(
                    execution_id=adm.execution_id, call_key="coordinator", mint_envelope=False
                ),
            )
            resolver = LumoraProfileResolver(
                profile_registry=worker_services.profile_registry,
                dispatch_store=dispatch_store,
                admission_store=adm_store,
            )
            decl_origin = AttemptOrigin(
                namespace=ns, workflow_id=wf_id, run_id="r-1", generation="g-1",
                attempt=1, activity_id="2", env_id="env-hash-1",
            )
            resolved = await resolver.resolve(
                "k8s-sandbox", origin=decl_origin, require_retained=True
            )
            assert isinstance(resolved, K8sRunnerConfig)
            with pytest.raises(InvocationContractError):
                await resolver.resolve("k8s-sandbox", origin=None, require_retained=True)
            with pytest.raises(InvocationContractError):
                await resolver.resolve("missing-profile", origin=decl_origin, require_retained=True)

        # Bound step without pending step lease fails closed.
        expected_env_id = environment_key(EnvironmentRef(owner_id="g-1", binding=("ws",)))
        bound_origin_1 = AttemptOrigin(
            namespace=ns, workflow_id=wf_id, run_id="r-1", generation="g-1",
            attempt=1, activity_id="3", env_id=expected_env_id,
        )
        with pytest.raises(GatewayAccessDeniedError):
            await services.envelope_provider(bound_origin_1)

        # Begin step registers pending lease bound to verified env_id; wrong env_id is rejected.
        lease = await services.remote_dispatcher.external_steps.begin_step(
            execution_id=adm.execution_id,
            call_key="s1#1",
            attempt=1,
            slot_path="steps[0].binding",
            operation_key="artifacts.store@1",
            namespace=ns,
            workflow_id=wf_id,
            env_owner_workflow_id=wf_id,
            env_owner_name="ws",
        )
        wrong_env_origin = bound_origin_1.model_copy(update={"env_id": "wrong-env-hash"})
        with pytest.raises(GatewayAccessDeniedError):
            await services.envelope_provider(wrong_env_origin)
        env_bytes = await services.envelope_provider(bound_origin_1)
        assert env_bytes is not None
        # A different activity_id cannot steal or reuse the claimed step lease.
        rogue_origin = bound_origin_1.model_copy(update={"activity_id": "4"})
        with pytest.raises(GatewayAccessDeniedError):
            await services.envelope_provider(rogue_origin)

        # Workflow teardown revokes lingering step tokens cleanly.
        tok_id = await services.envelope_provider.last_token_id_for_step(
            namespace=ns, workflow_id=wf_id, lease_id=lease.lease_id
        )
        assert tok_id is not None
        await services.envelope_provider.complete_workflow(
            namespace=ns, workflow_id=wf_id, succeeded=False, reason="wf_cancelled"
        )
        assert (
            await services.envelope_provider.last_token_id_for_step(
                namespace=ns, workflow_id=wf_id, lease_id=lease.lease_id
            )
            is None
        )


@pytest.mark.asyncio
async def test_external_step_unknown_and_cancel_preserve_budget_hold_b04(tmp_path: Path):
    """Verify ADR-0003 B-04: UNKNOWN timeout/cancel holds budget; PRE_DISPATCH releases."""
    settings = _make_settings(tmp_path)
    async with compose_platform(settings) as services:
        assert services.remote_dispatcher is not None
        assert services.budget_ledger is not None
        assert services.envelope_provider is not None
        assert services.occurrence_lookup is not None
        adm = await _admit_single_op_program(services, name="b04-hold-prog")
        ns, wf_id = "local", adm.execution_id
        ext = services.remote_dispatcher.external_steps
        await services.envelope_provider.register_pending_workflow(
            namespace=ns,
            workflow_id=wf_id,
            registration=AttemptDispatchRegistration(
                execution_id=adm.execution_id, call_key="coordinator", mint_envelope=False
            ),
        )
        await services.envelope_provider(
            AttemptOrigin(
                namespace=ns, workflow_id=wf_id, run_id="r-b04", generation="g-b04",
                attempt=1, activity_id=None, env_id=None,
            )
        )

        # 1. Timeout / UNKNOWN failure (even if token lookup missed) -> HELD_OUTCOME_UNKNOWN!
        lease1 = await ext.begin_step(
            execution_id=adm.execution_id, call_key="s1#1", attempt=1,
            slot_path="steps[0].binding", operation_key="artifacts.store@1",
            namespace=ns, workflow_id=wf_id, reserved_microusd=500,
            env_owner_workflow_id=wf_id, env_owner_name="ws",
        )
        await ext.finish_step(
            execution_id=adm.execution_id, call_key="s1#1", attempt=1, lease_id=lease1.lease_id,
            slot_path=lease1.slot_path, namespace=ns, workflow_id=wf_id,
            succeeded=False, cancelled=False, dispatch_phase=DispatchPhase.UNKNOWN,
            error_message="remote timeout", owns_ledger_key=lease1.owns_ledger_key,
        )
        entry1 = await services.budget_ledger.get_entry(
            adm.root_execution_id,
            LedgerEntryKey(execution_id=adm.execution_id, call_key="s1#1", attempt=1),
        )
        assert entry1 is not None
        assert entry1.status is LedgerEntryStatus.HELD_OUTCOME_UNKNOWN

        # 2. Cancellation -> HELD_OUTCOME_UNKNOWN + StepOccurrenceStatus.CANCELLED!
        lease2 = await ext.begin_step(
            execution_id=adm.execution_id, call_key="s1#2", attempt=1,
            slot_path="steps[0].binding", operation_key="artifacts.store@1",
            namespace=ns, workflow_id=wf_id, reserved_microusd=400,
            env_owner_workflow_id=wf_id, env_owner_name="ws",
        )
        await ext.finish_step(
            execution_id=adm.execution_id, call_key="s1#2", attempt=1, lease_id=lease2.lease_id,
            slot_path=lease2.slot_path, namespace=ns, workflow_id=wf_id,
            succeeded=False, cancelled=True, dispatch_phase=DispatchPhase.PRE_DISPATCH,
            error_message="cancelled", owns_ledger_key=lease2.owns_ledger_key,
        )
        entry2 = await services.budget_ledger.get_entry(
            adm.root_execution_id,
            LedgerEntryKey(execution_id=adm.execution_id, call_key="s1#2", attempt=1),
        )
        assert entry2 is not None
        assert entry2.status is LedgerEntryStatus.HELD_OUTCOME_UNKNOWN
        page = await services.occurrence_lookup(adm.execution_id, "user:alice")
        assert page is not None
        by_call = {item.call_key: item for item in page.items}
        assert by_call["s1#2"].status is StepOccurrenceStatus.CANCELLED

        # 3. Affirmative PRE_DISPATCH with no minted token -> RELEASED_PRE_DISPATCH!
        lease3 = await ext.begin_step(
            execution_id=adm.execution_id, call_key="s1#3", attempt=1,
            slot_path="steps[0].binding", operation_key="artifacts.store@1",
            namespace=ns, workflow_id=wf_id, reserved_microusd=300,
            env_owner_workflow_id=wf_id, env_owner_name="ws",
        )
        await ext.finish_step(
            execution_id=adm.execution_id, call_key="s1#3", attempt=1, lease_id=lease3.lease_id,
            slot_path=lease3.slot_path, namespace=ns, workflow_id=wf_id,
            succeeded=False, cancelled=False, dispatch_phase=DispatchPhase.PRE_DISPATCH,
            error_message="pre-dispatch rejected", owns_ledger_key=lease3.owns_ledger_key,
        )
        entry3 = await services.budget_ledger.get_entry(
            adm.root_execution_id,
            LedgerEntryKey(execution_id=adm.execution_id, call_key="s1#3", attempt=1),
        )
        assert entry3 is not None
        assert entry3.status is LedgerEntryStatus.RELEASED_PRE_DISPATCH


@pytest.mark.asyncio
async def test_remote_approval_pause_and_slim_worker_bootstrap(tmp_path: Path):
    """Verify ApprovalPolicy pause/resume via AttemptGateway and slim compose_worker root."""
    settings = _make_settings(tmp_path, cron_poll_interval_seconds=60.0)
    # 1. Slim worker boots cleanly with durable FileBlobStore & profile_resolver (no cron/auth).
    async with compose_worker(settings) as worker_services:
        assert worker_services.profile_resolver is not None
        ref = await worker_services.blob_store.put(b'{"big":"payload"}')
        assert await worker_services.blob_store.get(ref) == b'{"big":"payload"}'

    # 2. ExternalStepLifecycle durable ApprovalPolicy pause -> resolve -> begin_step succeeds!
    async with compose_platform(settings) as services:
        assert services.remote_dispatcher is not None
        assert services.attempt_gateway is not None
        adm = await _admit_single_op_program(
            services, name="approval-pause-prog", approval_policy="required"
        )
        ext = services.remote_dispatcher.external_steps

        # Unapproved begin_step fails closed.
        with pytest.raises(Exception, match="requires approval"):
            await ext.begin_step(
                execution_id=adm.execution_id, call_key="s1#1", attempt=1,
                slot_path="steps[0].binding", operation_key="artifacts.store@1",
                namespace="local", workflow_id=adm.execution_id,
            )

        # Durable pause via ensure_step_approval + poll_step_approval resolves on human approval.
        status, _ = await ext.ensure_step_approval(
            execution_id=adm.execution_id,
            call_key="s1#1",
            attempt=1,
            slot_path="steps[0].binding",
            operation_key="artifacts.store@1",
        )
        assert status == "pending"
        wait_task = asyncio.create_task(
            ext.poll_step_approval(
                execution_id=adm.execution_id,
                call_key="s1#1",
                attempt=1,
                slot_path="steps[0].binding",
                operation_key="artifacts.store@1",
                wait_seconds=5.0,
            )
        )
        pending = await services.attempt_gateway.list_approvals_for_execution(
            adm.execution_id, pending_only=True
        )
        assert len(pending) == 1
        await services.attempt_gateway.resolve_approval_for_execution(
            adm.execution_id,
            pending[0].approval_id,
            ApprovalDecision(approved=True, actor_id="user:alice", reason="lgtm"),
        )
        final_status, _ = await wait_task
        assert final_status == "approved"

        # Now begin_step verifies the persisted approval decision in AttemptStateStore and succeeds!
        assert services.envelope_provider is not None
        await services.envelope_provider.register_pending_workflow(
            namespace="local",
            workflow_id=adm.execution_id,
            registration=AttemptDispatchRegistration(
                execution_id=adm.execution_id, call_key="coordinator", mint_envelope=False
            ),
        )
        await services.envelope_provider(
            AttemptOrigin(
                namespace="local", workflow_id=adm.execution_id, run_id="r-apr",
                generation="g-apr", attempt=1, activity_id=None, env_id=None,
            )
        )
        lease = await ext.begin_step(
            execution_id=adm.execution_id, call_key="s1#1", attempt=1,
            slot_path="steps[0].binding", operation_key="artifacts.store@1",
            namespace="local", workflow_id=adm.execution_id,
            env_owner_workflow_id=adm.execution_id, env_owner_name="ws",
        )
        assert lease.operation_key == "artifacts.store@1"
        await ext.finish_step(
            execution_id=adm.execution_id, call_key="s1#1", attempt=1, lease_id=lease.lease_id,
            slot_path=lease.slot_path, namespace="local", workflow_id=adm.execution_id,
            succeeded=True, raw_value={"ok": True}, owns_ledger_key=lease.owns_ledger_key,
        )


@pytest.mark.asyncio
async def test_unified_admitted_run_e2e_child_program_durable_blob_and_approval(tmp_path: Path):
    """End-to-end LocalRunHost admitted run: approval pause, child program & durable Claim-Check."""
    async with AsyncExitStack() as stack:
        proxy_app = FastAPI()
        port = await stack.enter_async_context(serve_asgi_all_interfaces(proxy_app))
        gw_url = f"http://127.0.0.1:{port}"
        settings = PlatformSettings(
            host=LocalHostConfig(default_target=ThreadRunnerConfig()),
            storage=StorageKind.MEMORY,
            authentication=AuthenticationKind.DEVELOPMENT,
            development_user="alice",
            attempt_token_signing_key=SecretStr("step2-e2e-local-signing-key-32b!"),
            attempt_gateway_url=gw_url,
            artifact_directory=tmp_path / "artifacts",
            execution_profiles={
                "trusted-worker": ThreadRunnerConfig(),
                "k8s-sandbox": K8sRunnerConfig(image="lumora-receiver:v4-m8"),
            },
            default_execution_profile="trusted-worker",
        )
        services = await stack.enter_async_context(compose_platform(settings))
        assert services.program_publisher is not None
        assert services.admissions is not None
        assert services.execution_runner is not None
        assert services.attempt_gateway is not None
        assert services.occurrence_lookup is not None
        proxy_app.mount(
            "/",
            create_app(
                authenticate=services.authenticate,
                catalog=services.catalog,
                admissions=services.admissions,
                attempt_gateway=services.attempt_gateway,
            ),
        )

        # Child program: one artifacts.store@1 step requiring human approval, small blob threshold!
        child_graph = {
            "entry_steps": ["store"],
            "inline_value_threshold_bytes": 256,
            "steps": [
                {
                    "uid": "store",
                    "binding": {
                        "kind": "operation",
                        "operation_key": "artifacts.store@1",
                        "config": {"namespace": "child-ns-" + ("x" * 100)},
                        "approval_policy": "required",
                        "placement_profile": "trusted-worker",
                    },
                    "input_mapping": {
                        "name": "input.name",
                        "content_base64": "input.content_base64",
                    },
                }
            ],
            "output_mapping": {"staged_sha": "results.store.sha256"},
        }
        child_draft = await services.program_publisher.create_draft(
            "user:alice", name="step2-child", coordinator_key="lumora.graph@1", config=child_graph
        )
        child_rev = await services.program_publisher.publish(child_draft.program_id, "user:alice")

        parent_graph = {
            "entry_steps": ["stage_parent"],
            "steps": [
                {
                    "uid": "stage_parent",
                    "binding": {
                        "kind": "operation",
                        "operation_key": "artifacts.store@1",
                        "config": {"namespace": "parent-ns"},
                        "placement_profile": "trusted-worker",
                    },
                    "input_mapping": {
                        "name": "input.name",
                        "content_base64": "input.content_base64",
                    },
                },
                {
                    "uid": "run_child",
                    "binding": {
                        "kind": "program",
                        "program_id": str(child_rev.program_id),
                        "revision": child_rev.revision,
                    },
                    "input_mapping": {
                        "name": "input.name",
                        "content_base64": "input.content_base64",
                    },
                },
            ],
            "edges": [{"source": "stage_parent", "target": "run_child"}],
            "output_mapping": {"child_sha": "results.run_child.output.staged_sha"},
        }
        parent_draft = await services.program_publisher.create_draft(
            "user:alice", name="step2-parent", coordinator_key="lumora.graph@1", config=parent_graph
        )
        parent_rev = await services.program_publisher.publish(
            parent_draft.program_id, "user:alice"
        )
        adm = await services.admissions.admit(
            AdmitExecutionRequest(
                tenant_id="default",
                principal_id="user:alice",
                program_id=parent_rev.program_id,
                program_revision=parent_rev.revision,
                placement=ExecutionPlacement.TRUSTED,
                remote_execution=True,
                budget_spec=ExecutionBudgetSpec(max_cost_microusd=50_000, max_wall_seconds=60),
            )
        )
        payload = {
            "name": "hello-" + ("y" * 120) + ".txt",
            "content_base64": base64.b64encode(b"unified-step2-payload-" * 8).decode("ascii"),
        }
        run_task = asyncio.create_task(
            services.execution_runner.execute_local(
                adm.execution_id,
                tenant_id="default",
                principal_id="user:alice",
                input_data=payload,
                remote_execution=True,
            )
        )
        # Wait for the child step's durable approval pause in AttemptGateway, then approve!
        pending = ()
        for _ in range(100):
            pending = await services.attempt_gateway.list_approvals_for_execution(
                adm.execution_id, pending_only=True
            )
            if pending:
                break
            await asyncio.sleep(0.05)
        assert len(pending) == 1
        assert pending[0].request.action == "operation:artifacts.store@1"
        await services.attempt_gateway.resolve_approval_for_execution(
            adm.execution_id,
            pending[0].approval_id,
            ApprovalDecision(approved=True, actor_id="user:alice", reason="approved"),
        )
        res = await run_task
        assert isinstance(res.output, dict)
        assert len(res.output["output"]["child_sha"]) == 64

        # Durable FileBlobStore persisted the spilled Claim-Check value on disk!
        blob_files = list((tmp_path / "artifacts" / ".blobs").glob("*.blob"))
        assert len(blob_files) >= 1

        # Both child-Program occurrence AND leaf operation occurrence were recorded!
        page = await services.occurrence_lookup(adm.execution_id, "user:alice")
        assert page is not None
        kinds = {item.target_kind for item in page.items}
        assert {"program", "operation"} <= kinds
        assert all(item.status is StepOccurrenceStatus.COMPLETED for item in page.items)

