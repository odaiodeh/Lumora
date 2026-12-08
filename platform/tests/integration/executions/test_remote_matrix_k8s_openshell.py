"""Live M8 Remote Matrix, Named Environments, RE-09 Zero-Vault & Adverse Cleanup E2E (C9)."""

import asyncio
import os
import uuid
from contextlib import AsyncExitStack
from typing import Any

import httpx
import pytest
from runengine.adapters.coordination.config import LocalHostConfig, TemporalHostConfig
from runengine.adapters.coordination.local.factory import Factory as LocalHostFactory
from runengine.adapters.coordination.temporal.worker import CoordinationWorker
from runengine.adapters.invocation.environment_store import SqliteEnvironmentStore
from runengine.bootstrap.executors import InvocationExecutorBuilder
from runengine.bootstrap.hosts import RunHostBuilder
from runengine.coordination import OwnedEnvironment, RunRequest
from runengine.coordination.children import child_run_id
from runengine.invocation.config import ExecutorConfig, ProcessRunnerConfig, ThreadRunnerConfig
from runengine.invocation.profiles import ProfileTarget
from support import kubernetes_deployment, openshell_deployment
from support.deployment_backend import NetworkEndpoint
from support.m6_fixtures import (
    CANARY_OAUTH_ACCESS,
    CANARY_OAUTH_CLIENT_SECRET,
    CANARY_OAUTH_REFRESH,
    CANARY_STATIC_SECRET,
)
from support.m8_remote_worker import (
    run_matrix_single_step_coordinator,
    run_parent_shared_env_coordinator,
    run_zero_vault_remote_coordinator,
)
from temporalio.client import Client as TemporalClient

from lumora.executions.gateway import FORBIDDEN_ZERO_VAULT_ENV_VARS, decode_attempt_envelope
from lumora.executions.gateway.adapters.run_engine_envelope import AttemptDispatchRegistration

from .conftest import remote_zero_vault_control_plane, replay_and_audit_workflows


class _StaticProfileResolver:
    """Worker-side RE-11 ProfileResolver for M8 live matrix tests (zero configs in history)."""

    def __init__(self, profiles: dict[str, ExecutorConfig]) -> None:
        self._profiles = dict(profiles)

    def resolve(
        self, profile_name: str, *, origin: Any = None, require_retained: bool = False
    ) -> ExecutorConfig:
        del origin, require_retained
        return self._profiles[profile_name]

TEMPORAL_ENDPOINT = os.environ.get("LUMORA_TEST_TEMPORAL_ENDPOINT", "127.0.0.1:7234")
APP_MODULES = (
    "support.m8_remote_worker",
    "lumora.bootstrap",
    "lumora.executions",
    "lumora.programs",
)


@pytest.mark.e2e
@pytest.mark.asyncio
async def test_local_and_temporal_execution_matrix_all_runners(tmp_path):
    """Verify all 8 cells of {Local, Temporal} x {Thread, Process, K8s, OpenShell}."""
    async with AsyncExitStack() as stack:
        k8s = await stack.enter_async_context(kubernetes_deployment.backend())
        openshell = await stack.enter_async_context(openshell_deployment.backend())
        t_client = await TemporalClient.connect(TEMPORAL_ENDPOINT)
        t_cfg = TemporalHostConfig(
            endpoint=TEMPORAL_ENDPOINT,
            task_queue=f"lumora-m8-matrix-{uuid.uuid4().hex[:8]}",
            invocation_timeout_seconds=120.0,
            invocation_heartbeat_timeout_seconds=None,
        )
        targets: dict[str, ExecutorConfig] = {
            "thread": ThreadRunnerConfig(),
            "process": ProcessRunnerConfig(),
            "k8s": k8s.target,
            "openshell": openshell.target,
        }
        resolver = _StaticProfileResolver(targets)
        worker_owner = await stack.enter_async_context(
            CoordinationWorker(
                t_cfg,
                executor=InvocationExecutorBuilder.create(ThreadRunnerConfig()),
                application_modules=APP_MODULES,
                profile_resolver=resolver,
            )
        )
        await stack.enter_async_context(worker_owner.create_worker(t_client))
        local_host = await stack.enter_async_context(
            LocalHostFactory.create(LocalHostConfig(), profile_resolver=resolver)
        )
        temporal_host = await stack.enter_async_context(RunHostBuilder.create(t_cfg))

        temporal_wf_ids: list[str] = []

        for host_name, host in (("local", local_host), ("temporal", temporal_host)):
            for runner_name in targets:
                wf_id = f"m8-mat-{host_name}-{runner_name}-{uuid.uuid4().hex[:6]}"
                ws_dir = (
                    str(tmp_path / f"{host_name}-{runner_name}")
                    if runner_name in {"thread", "process"}
                    else None
                )
                inspect_task = (
                    asyncio.create_task(k8s.inspect_receiver())
                    if runner_name == "k8s" and host_name == "local" and k8s.inspect_receiver
                    else None
                )
                handle = await host.start(
                    RunRequest.create(
                        run_matrix_single_step_coordinator,
                        run_id=wf_id,
                        input={
                            "profile_name": runner_name,
                            "action": "write",
                            "rel_path": f"{host_name}_{runner_name}.txt",
                            "content": f"{host_name}:{runner_name}",
                            "workspace_dir": ws_dir,
                        },
                    )
                )
                res = await handle.result()
                assert res["value"] == f"{host_name}:{runner_name}"
                if host_name == "temporal":
                    temporal_wf_ids.append(wf_id)
                if runner_name in {"k8s", "openshell"}:
                    assert res["system"] == "Linux"
                    assert res["image_marker"] == "lumora-platform-e2e-v4"
                    assert res["pymongo_installed"] is False
                    assert res["redis_installed"] is False
                if inspect_task is not None:
                    ev = await inspect_task
                    assert ev.non_root is True
                    assert ev.host_access is False
                    assert ev.automount_sa_token is False
                    assert not (ev.environment_names & FORBIDDEN_ZERO_VAULT_ENV_VARS)
                if runner_name == "k8s":
                    await k8s.assert_clean()
                elif runner_name == "openshell":
                    await openshell.assert_clean()

        await replay_and_audit_workflows(t_client, temporal_wf_ids)


@pytest.mark.e2e
@pytest.mark.asyncio
async def test_remote_named_environments_child_imports_and_borrower_non_deletion(tmp_path):
    """Verify multi-step shared env, child imports, borrower non-deletion & cleanup on K8s + OS."""
    async with AsyncExitStack() as stack:
        k8s = await stack.enter_async_context(kubernetes_deployment.backend())
        openshell = await stack.enter_async_context(openshell_deployment.backend())
        t_client = await TemporalClient.connect(TEMPORAL_ENDPOINT)
        t_cfg = TemporalHostConfig(
            endpoint=TEMPORAL_ENDPOINT,
            task_queue=f"lumora-m8-envs-{uuid.uuid4().hex[:8]}",
            invocation_timeout_seconds=120.0,
            invocation_heartbeat_timeout_seconds=None,
        )
        env_resolver = _StaticProfileResolver({"k8s": k8s.target, "openshell": openshell.target})
        worker_owner = await stack.enter_async_context(
            CoordinationWorker(
                t_cfg,
                executor=InvocationExecutorBuilder.create(ThreadRunnerConfig()),
                application_modules=APP_MODULES,
                environment_store=SqliteEnvironmentStore(tmp_path / "m8_envs.sqlite"),
                profile_resolver=env_resolver,
            )
        )
        await stack.enter_async_context(worker_owner.create_worker(t_client))
        temporal_host = await stack.enter_async_context(RunHostBuilder.create(t_cfg))

        wf_ids: list[str] = []
        for label, remote_backend, ws_dir, scratch_dir in (
            ("k8s", k8s, "/app/lumora-m8-shared-k8s", "/app/lumora-m8-scratch-k8s"),
            ("openshell", openshell, "/sandbox/lumora-m8-shared", "/sandbox/lumora-m8-scratch"),
        ):
            wf_id = f"m8-env-{label}-{uuid.uuid4().hex[:6]}"
            handle = await temporal_host.start(
                RunRequest.create(
                    run_parent_shared_env_coordinator,
                    run_id=wf_id,
                    input={
                        "workspace_dir": ws_dir,
                        "scratch_dir": scratch_dir,
                        "child_scratch_profile": label,
                    },
                    environments={"workspace": OwnedEnvironment(target=ProfileTarget(name=label))},
                )
            )
            res = await handle.result()
            parent_host = res["step1"]["hostname"]
            assert res["step2"]["hostname"] == parent_host
            assert res["child_ok"]["borrowed"]["hostname"] == parent_host
            assert res["child_ok"]["scratch"]["hostname"] != parent_host
            assert res["child_failed"] is True
            assert res["step3"]["hostname"] == parent_host
            assert res["step3"]["value"] == "parent-1+parent-2+child"
            await remote_backend.assert_clean()
            wf_ids.extend(
                [wf_id, child_run_id(wf_id, "child-ok"), child_run_id(wf_id, "child-fail")]
            )

        await replay_and_audit_workflows(t_client, wf_ids)


async def _assert_retained_artifacts(cp: Any, minted_token_ids: list[str]) -> None:
    retained_grants = await cp.artifact_repo.pending(after="", limit=20)
    assert len(retained_grants) >= 4
    deliverable_events = [
        ev
        for tid in minted_token_ids
        for ev in await cp.gateway.recorded_events(tid)
        if ev.event_type == "deliverable.retained"
    ]
    assert len(deliverable_events) == 4
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=cp.app), base_url="http://test"
    ) as art_client:
        for ev in deliverable_events:
            assert CANARY_STATIC_SECRET not in str(ev.payload)
            assert "[REDACTED]" in str(ev.payload)
            art_id = str(ev.payload["artifact_id"])
            lbl = str(ev.payload["label"])
            dl = await art_client.get(f"/api/artifacts/{art_id}/content")
            assert dl.status_code == 200, dl.text
            assert dl.content == f"m8-deliverable:{lbl}".encode()


@pytest.mark.e2e
@pytest.mark.asyncio
async def test_remote_zero_vault_re09_isolation_egress_proxy_taint_and_adverse_cleanup(tmp_path):
    """Verify RE-09 Zero-Vault, EgressAuthProxy, taint & adverse deliverable retention remotely."""
    call_keys = (
        "zv-sec-k8s",
        "zv-oauth-k8s",
        "zv-fail-k8s",
        "zv-sec-openshell",
        "zv-oauth-openshell",
        "zv-fail-openshell",
    )
    async with AsyncExitStack() as stack:
        cp = await stack.enter_async_context(
            remote_zero_vault_control_plane(call_keys, artifact_dir=tmp_path / "artifacts")
        )
        k8s = await stack.enter_async_context(kubernetes_deployment.backend())
        openshell = await stack.enter_async_context(openshell_deployment.backend())
        t_client = await TemporalClient.connect(TEMPORAL_ENDPOINT)

        minted_tokens: list[str] = []
        minted_token_ids: list[str] = []

        async def _capturing_provider(origin: Any) -> bytes:
            raw = await cp.envelope_provider(origin)
            minted_tokens.append(decode_attempt_envelope(raw).attempt_token.get_secret_value())
            tid = await cp.envelope_provider.last_token_id_for_workflow(
                namespace=origin.namespace, workflow_id=origin.workflow_id
            )
            if tid:
                minted_token_ids.append(tid)
            return raw

        t_cfg = TemporalHostConfig(
            endpoint=TEMPORAL_ENDPOINT,
            task_queue=f"lumora-m8-zv-{uuid.uuid4().hex[:8]}",
            invocation_timeout_seconds=120.0,
            invocation_heartbeat_timeout_seconds=None,
        )
        os_target = await stack.enter_async_context(
            openshell.configured((NetworkEndpoint("host.openshell.internal", cp.port),))
        )
        k8s_target = await stack.enter_async_context(
            k8s.configured((NetworkEndpoint("host.docker.internal", cp.port),))
        )
        zv_resolver = _StaticProfileResolver({"k8s": k8s_target, "openshell": os_target})
        worker_owner = await stack.enter_async_context(
            CoordinationWorker(
                t_cfg,
                executor=InvocationExecutorBuilder.create(ThreadRunnerConfig()),
                application_modules=APP_MODULES,
                envelope_provider=_capturing_provider,
                profile_resolver=zv_resolver,
            )
        )
        await stack.enter_async_context(worker_owner.create_worker(t_client))
        temporal_host = await stack.enter_async_context(RunHostBuilder.create(t_cfg))

        wf_ids: list[str] = []
        for label, remote_backend, gw_host in (
            ("k8s", k8s, "host.docker.internal"),
            ("openshell", openshell, "host.openshell.internal"),
        ):
            gw_url = f"http://{gw_host}:{cp.port}"

            wf_sec = f"m8-zv-sec-{label}-{uuid.uuid4().hex[:6]}"
            await cp.envelope_provider.register_pending_workflow(
                namespace=t_cfg.namespace,
                workflow_id=wf_sec,
                registration=AttemptDispatchRegistration(
                    execution_id=cp.admission_execution_id,
                    call_key=f"zv-sec-{label}",
                    operation_key="m6.secret_echo@1",
                    gateway_url=gw_url,
                ),
            )
            sec_res = await (
                await temporal_host.start(
                    RunRequest.create(
                        run_zero_vault_remote_coordinator,
                        run_id=wf_sec,
                        input={
                            "profile_name": label,
                            "label": f"{label}-secret",
                            "secret_resource_id": str(cp.secret_resource_id),
                            "issue_artifact_grant": True,
                            "expected_secret_len": len(CANARY_STATIC_SECRET),
                            "echo_secret_for_redaction_test": True,
                        },
                    )
                )
            ).result()
            await cp.envelope_provider.complete_workflow(
                namespace=t_cfg.namespace, workflow_id=wf_sec, succeeded=True
            )
            assert sec_res["token_in_env"] is False and sec_res["placement"] == "sandboxed"
            assert sec_res["pymongo_installed"] is False and sec_res["redis_installed"] is False
            assert sec_res["redeemed_ok"] is True
            assert CANARY_STATIC_SECRET not in sec_res["redacted_echo"]
            assert "[REDACTED]" in sec_res["redacted_echo"]
            assert sec_res["artifact_grant_id"] == "artifact@1"
            await remote_backend.assert_clean()
            wf_ids.append(wf_sec)

            wf_oauth = f"m8-zv-oauth-{label}-{uuid.uuid4().hex[:6]}"
            await cp.envelope_provider.register_pending_workflow(
                namespace=t_cfg.namespace,
                workflow_id=wf_oauth,
                registration=AttemptDispatchRegistration(
                    execution_id=cp.admission_execution_id,
                    call_key=f"zv-oauth-{label}",
                    operation_key="m6.jira_http@1",
                    gateway_url=gw_url,
                ),
            )
            oauth_res = await (
                await temporal_host.start(
                    RunRequest.create(
                        run_zero_vault_remote_coordinator,
                        run_id=wf_oauth,
                        input={
                            "profile_name": label,
                            "label": f"{label}-oauth",
                            "connection_id": str(cp.connection_id),
                            "egress_url": (
                                "https://api.atlassian.com/ex/jira/cloud-9/rest/api/3/myself"
                            ),
                        },
                    )
                )
            ).result()
            await cp.envelope_provider.complete_workflow(
                namespace=t_cfg.namespace, workflow_id=wf_oauth, succeeded=True
            )
            assert oauth_res["token_in_env"] is False and oauth_res["proxy_status"] == 200
            assert "m8-remote-jira" in oauth_res["proxy_body"]
            assert CANARY_OAUTH_ACCESS not in oauth_res["proxy_body"]
            await remote_backend.assert_clean()
            wf_ids.append(wf_oauth)

            wf_fail = f"m8-zv-fail-{label}-{uuid.uuid4().hex[:6]}"
            await cp.envelope_provider.register_pending_workflow(
                namespace=t_cfg.namespace,
                workflow_id=wf_fail,
                registration=AttemptDispatchRegistration(
                    execution_id=cp.admission_execution_id,
                    call_key=f"zv-fail-{label}",
                    operation_key="m6.secret_echo@1",
                    gateway_url=gw_url,
                ),
            )
            fail_handle = await temporal_host.start(
                RunRequest.create(
                    run_zero_vault_remote_coordinator,
                    run_id=wf_fail,
                    input={
                        "profile_name": label,
                        "label": f"{label}-adverse",
                        "secret_resource_id": str(cp.secret_resource_id),
                        "issue_artifact_grant": True,
                        "expected_secret_len": len(CANARY_STATIC_SECRET),
                        "fail_after_deliverable": True,
                    },
                )
            )
            with pytest.raises(Exception) as exc_info:
                await fail_handle.result()
            await cp.envelope_provider.complete_workflow(
                namespace=t_cfg.namespace, workflow_id=wf_fail, succeeded=False
            )
            assert CANARY_STATIC_SECRET not in str(exc_info.value)
            assert "[REDACTED]" in str(exc_info.value)
            await remote_backend.assert_clean()
            wf_ids.append(wf_fail)

        await _assert_retained_artifacts(cp, minted_token_ids)
        assert any(
            req.headers.get("authorization") == f"Bearer {CANARY_OAUTH_ACCESS}"
            for req in cp.upstream_requests
        )
        forbidden = [
            CANARY_STATIC_SECRET,
            CANARY_OAUTH_ACCESS,
            CANARY_OAUTH_REFRESH,
            CANARY_OAUTH_CLIENT_SECRET,
        ]
        for tok in minted_tokens:
            forbidden.append(tok)
            forbidden.extend(part for part in tok.split(".") if len(part) >= 12)
        await replay_and_audit_workflows(t_client, wf_ids, forbidden_canaries=tuple(forbidden))
