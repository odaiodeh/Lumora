"""Live public Control Plane HTTP launch with separate API & Temporal Worker processes on K8s."""

import asyncio
import base64
import hashlib
import json
import os
import sys
import uuid
from contextlib import AsyncExitStack, suppress
from typing import Any

import httpx
import pytest
from cryptography.fernet import Fernet
from fastapi import FastAPI
from pydantic import SecretStr
from pymongo import AsyncMongoClient
from runengine.adapters.coordination.config import TemporalHostConfig
from runengine.invocation.config import ThreadRunnerConfig
from support import kubernetes_deployment
from support.deployment_backend import NetworkEndpoint
from temporalio.api.enums.v1 import EventType
from temporalio.client import Client as TemporalClient

from lumora.api.app import create_app
from lumora.bootstrap.platform import compose_platform
from lumora.bootstrap.settings.platform_settings import (
    AuthenticationKind,
    PlatformSettings,
    StorageKind,
)
from lumora.budgets import LedgerEntryKey, LedgerEntryStatus
from lumora.executions.gateway import FORBIDDEN_ZERO_VAULT_ENV_VARS

from .conftest import replay_and_audit_workflows, serve_asgi_all_interfaces

TEMPORAL_ENDPOINT = os.environ.get("LUMORA_TEST_TEMPORAL_ENDPOINT", "127.0.0.1:7234")
SPILL_PAYLOAD_BYTES = b"claim-check-worker-spill-payload-v4-" * 8
SPILL_EXPECTED_SHA256 = hashlib.sha256(SPILL_PAYLOAD_BYTES).hexdigest()


def _build_k8s_env_graph() -> dict[str, Any]:
    return {
        "entry_steps": ["stage"],
        "environments": {"ws": {"kind": "owned", "profile": "k8s-sandbox"}},
        "steps": [
            {
                "uid": "stage",
                "binding": {
                    "kind": "operation",
                    "operation_key": "artifacts.store@1",
                    "config": {"namespace": "m8"},
                    "environment": "ws",
                },
                "input_mapping": {
                    "name": "input.name",
                    "content_base64": "input.content_base64",
                },
            },
            {
                "uid": "verify",
                "binding": {
                    "kind": "operation",
                    "operation_key": "verification.run_check@1",
                    "config": {
                        "check_name": "m8-k8s-verify",
                        "command": [
                            "python3",
                            "-c",
                            "import platform, socket, sys; "
                            "d = sys.stdin.read(); "
                            "print(f'K8S_OK:{platform.system()}:{socket.gethostname()}:{d}')",
                        ],
                    },
                    "environment": "ws",
                },
                "input_mapping": {
                    "candidate_kind": "input.candidate_kind",
                    "candidate_path": "results.stage.staged_path",
                    "expected_sha256": "results.stage.sha256",
                },
            },
        ],
        "edges": [{"source": "stage", "target": "verify"}],
    }


def _build_child_owned_env_graph() -> dict[str, Any]:
    return {
        "entry_steps": ["borrowed_probe"],
        "inline_value_threshold_bytes": 256,
        "environments": {
            "borrowed_ws": {"kind": "imported"},
            "child_own": {"kind": "owned", "profile": "k8s-sandbox"},
        },
        "steps": [
            {
                "uid": "borrowed_probe",
                "binding": {
                    "kind": "operation",
                    "operation_key": "verification.run_check@1",
                    "config": {
                        "check_name": "child-borrowed-host",
                        "command": ["python3", "-c", "import socket; print(socket.gethostname())"],
                    },
                    "environment": "borrowed_ws",
                },
                "input_mapping": {
                    "candidate_kind": "input.candidate_kind",
                    "candidate_path": "input.borrowed_path",
                },
            },
            {
                "uid": "child_stage",
                "binding": {
                    "kind": "operation",
                    "operation_key": "artifacts.store@1",
                    "config": {"namespace": "m8-child"},
                    "environment": "child_own",
                },
                "input_mapping": {
                    "name": "input.name",
                    "content_base64": "input.content_base64",
                },
            },
            {
                "uid": "child_own_probe",
                "binding": {
                    "kind": "operation",
                    "operation_key": "verification.run_check@1",
                    "config": {
                        "check_name": "child-owned-host",
                        "command": ["python3", "-c", "import socket; print(socket.gethostname())"],
                    },
                    "environment": "child_own",
                },
                "input_mapping": {
                    "candidate_kind": "input.candidate_kind",
                    "candidate_path": "results.child_stage.staged_path",
                },
            },
            {
                "uid": "worker_spill",
                "binding": {
                    "kind": "operation",
                    "operation_key": "artifacts.store@1",
                    "config": {"namespace": "m8-claim-check-spill"},
                    "environment": "child_own",
                },
                "input_mapping": {
                    "name": "input.spill_name",
                    "content_base64": "input.spill_content_base64",
                },
            },
        ],
        "edges": [
            {"source": "borrowed_probe", "target": "child_stage"},
            {"source": "child_stage", "target": "child_own_probe"},
            {"source": "child_own_probe", "target": "worker_spill"},
        ],
        "output_mapping": {
            "borrowed_stdout": "results.borrowed_probe.stdout",
            "child_stdout": "results.child_own_probe.stdout",
            "spill_size": "results.worker_spill.size_bytes",
            "spill_full": "results.worker_spill",
        },
    }


def _build_parent_with_child_env_graph(
    child_program_id: str, child_revision: int
) -> dict[str, Any]:
    return {
        "entry_steps": ["parent_stage"],
        "environments": {"parent_ws": {"kind": "owned", "profile": "k8s-sandbox"}},
        "steps": [
            {
                "uid": "parent_stage",
                "binding": {
                    "kind": "operation",
                    "operation_key": "artifacts.store@1",
                    "config": {"namespace": "m8-parent"},
                    "environment": "parent_ws",
                },
                "input_mapping": {
                    "name": "input.name",
                    "content_base64": "input.content_base64",
                },
            },
            {
                "uid": "parent_probe",
                "binding": {
                    "kind": "operation",
                    "operation_key": "verification.run_check@1",
                    "config": {
                        "check_name": "parent-host",
                        "command": ["python3", "-c", "import socket; print(socket.gethostname())"],
                    },
                    "environment": "parent_ws",
                },
                "input_mapping": {
                    "candidate_kind": "input.candidate_kind",
                    "candidate_path": "results.parent_stage.staged_path",
                },
            },
            {
                "uid": "run_child",
                "binding": {
                    "kind": "program",
                    "program_id": child_program_id,
                    "revision": child_revision,
                    "environment_imports": {"borrowed_ws": "parent_ws"},
                },
                "input_mapping": {
                    "name": "input.name",
                    "content_base64": "input.content_base64",
                    "spill_name": "input.spill_name",
                    "spill_content_base64": "input.spill_content_base64",
                    "candidate_kind": "input.candidate_kind",
                    "borrowed_path": "results.parent_stage.staged_path",
                },
            },
        ],
        "edges": [
            {"source": "parent_stage", "target": "parent_probe"},
            {"source": "parent_probe", "target": "run_child"},
        ],
        "output_mapping": {
            "parent_stdout": "results.parent_probe.stdout",
            "child_borrowed": "results.run_child.output.borrowed_stdout",
            "child_owned": "results.run_child.output.child_stdout",
            "spill_size": "results.run_child.output.spill_size",
            "spill_full": "results.run_child.output.spill_full",
        },
    }


def _build_slow_cancel_graph() -> dict[str, Any]:
    return {
        "entry_steps": ["stage"],
        "environments": {"ws": {"kind": "owned", "profile": "k8s-sandbox"}},
        "steps": [
            {
                "uid": "stage",
                "binding": {
                    "kind": "operation",
                    "operation_key": "artifacts.store@1",
                    "config": {"namespace": "m8-slow"},
                    "environment": "ws",
                },
                "input_mapping": {
                    "name": "input.name",
                    "content_base64": "input.content_base64",
                },
            },
            {
                "uid": "slow",
                "binding": {
                    "kind": "operation",
                    "operation_key": "verification.run_check@1",
                    "config": {
                        "check_name": "slow-cancel-hold",
                        "command": ["python3", "-c", "import time; time.sleep(60)"],
                    },
                    "environment": "ws",
                },
                "input_mapping": {
                    "candidate_kind": "input.candidate_kind",
                    "candidate_path": "results.stage.staged_path",
                },
            },
        ],
        "edges": [{"source": "stage", "target": "slow"}],
    }


async def _publish_and_admit(
    http: httpx.AsyncClient, *, name: str, config: dict[str, Any]
) -> tuple[str, int, str]:
    draft = await http.post(
        "/api/programs",
        json={"name": name, "coordinator_key": "lumora.graph@1", "config": config},
    )
    assert draft.status_code == 201, draft.text
    prog_id = draft.json()["program_id"]
    pub = await http.post(f"/api/programs/{prog_id}/publish")
    assert pub.status_code == 201, pub.text
    rev_num = int(pub.json()["revision"])
    adm = await http.post(
        "/api/admissions",
        json={
            "program_id": prog_id,
            "program_revision": rev_num,
            "placement": "sandboxed",
            "budget_spec": {"max_cost_microusd": 50_000, "max_wall_seconds": 120},
        },
    )
    assert adm.status_code == 201, adm.text
    return prog_id, rev_num, str(adm.json()["execution_id"])


async def _child_workflow_ids(t_client: TemporalClient, wf_id: str) -> list[str]:
    history = await t_client.get_workflow_handle(wf_id).fetch_history()
    return [
        ev.start_child_workflow_execution_initiated_event_attributes.workflow_id
        for ev in history.events
        if ev.event_type == EventType.EVENT_TYPE_START_CHILD_WORKFLOW_EXECUTION_INITIATED
    ]


async def _run_retained_k8s_scenario(
    http: httpx.AsyncClient, t_client: TemporalClient, k8s: Any
) -> str:
    inspect_task = asyncio.create_task(k8s.inspect_receiver()) if k8s.inspect_receiver else None
    _, _, exec_id = await _publish_and_admit(
        http, name="m8-public-k8s-launch", config=_build_k8s_env_graph()
    )
    payload_b64 = base64.b64encode(b"m8-k8s-public-payload").decode("ascii")
    exec_resp = await http.post(
        f"/api/admissions/{exec_id}/execute",
        json={
            "wait": True,
            "input_data": {
                "name": "candidate.txt",
                "content_base64": payload_b64,
                "candidate_kind": "file",
            },
        },
    )
    assert exec_resp.status_code == 200, exec_resp.text
    body = exec_resp.json()
    assert body["status"] == "completed" and body["occurrences"] == 2
    verify_out = body["output"]["output"]["verify"]
    assert verify_out["passed"] is True
    assert "K8S_OK:Linux:" in verify_out["stdout"]
    assert "m8-k8s-public-payload" in verify_out["stdout"]

    occ_resp = await http.get(f"/api/executions/{exec_id}/occurrences")
    assert occ_resp.status_code == 200, occ_resp.text
    occ_items = occ_resp.json()["items"]
    assert len(occ_items) == 2
    assert {item["target_key"] for item in occ_items} == {
        "artifacts.store@1",
        "verification.run_check@1",
    }
    assert all(item["status"] == "completed" for item in occ_items)
    if inspect_task is not None:
        ev = await inspect_task
        assert ev.non_root is True and ev.host_access is False
        assert ev.automount_sa_token is False
        assert not (ev.environment_names & FORBIDDEN_ZERO_VAULT_ENV_VARS)
    assert await _child_workflow_ids(t_client, exec_id) == []
    await k8s.assert_clean()
    return exec_id


async def _run_child_env_and_claim_check_scenario(
    http: httpx.AsyncClient, t_client: TemporalClient, k8s: Any
) -> tuple[str, list[str]]:
    child_pid, child_rev, _ = await _publish_and_admit(
        http, name="m8-child-owned-env", config=_build_child_owned_env_graph()
    )
    _, _, parent_exec_id = await _publish_and_admit(
        http,
        name="m8-parent-with-child-env",
        config=_build_parent_with_child_env_graph(child_pid, child_rev),
    )
    payload_b64 = base64.b64encode(b"probe-ok").decode("ascii")
    spill_b64 = base64.b64encode(SPILL_PAYLOAD_BYTES).decode("ascii")
    parent_resp = await http.post(
        f"/api/admissions/{parent_exec_id}/execute",
        json={
            "wait": True,
            "input_data": {
                "name": "probe.txt",
                "content_base64": payload_b64,
                "spill_name": "spill-" + ("x" * 120) + ".txt",
                "spill_content_base64": spill_b64,
                "candidate_kind": "file",
            },
        },
    )
    assert parent_resp.status_code == 200, parent_resp.text
    p_out = parent_resp.json()["output"]["output"]
    parent_host = str(p_out["parent_stdout"]).strip()
    borrowed_host = str(p_out["child_borrowed"]).strip()
    child_host = str(p_out["child_owned"]).strip()
    assert parent_host and borrowed_host == parent_host and child_host != parent_host
    assert p_out["spill_size"] == len(SPILL_PAYLOAD_BYTES)
    assert p_out["spill_full"]["sha256"] == SPILL_EXPECTED_SHA256
    child_wfs = await _child_workflow_ids(t_client, parent_exec_id)
    assert len(child_wfs) == 1
    await k8s.assert_clean()
    return parent_exec_id, child_wfs


async def _run_cancel_unknown_hold_scenario(
    http: httpx.AsyncClient, t_client: TemporalClient, k8s: Any, budget_ledger: Any
) -> None:
    _, _, cancel_exec_id = await _publish_and_admit(
        http, name="m8-slow-cancel-hold", config=_build_slow_cancel_graph()
    )
    payload_b64 = base64.b64encode(b"slow-ok").decode("ascii")
    slow_task = asyncio.create_task(
        http.post(
            f"/api/admissions/{cancel_exec_id}/execute",
            json={
                "wait": True,
                "input_data": {
                    "name": "slow.txt",
                    "content_base64": payload_b64,
                    "candidate_kind": "file",
                },
            },
        )
    )
    lkey = LedgerEntryKey(execution_id=cancel_exec_id, call_key="slow#1", attempt=1)
    for _ in range(120):
        entry = await budget_ledger.get_entry(cancel_exec_id, lkey)
        if entry is not None:
            break
        await asyncio.sleep(0.25)
    assert await budget_ledger.get_entry(cancel_exec_id, lkey) is not None
    await t_client.get_workflow_handle(cancel_exec_id).cancel()
    cancel_resp = await slow_task
    assert cancel_resp.status_code >= 400
    final_entry = await budget_ledger.get_entry(cancel_exec_id, lkey)
    assert final_entry is not None
    assert final_entry.status is LedgerEntryStatus.HELD_OUTCOME_UNKNOWN
    await k8s.assert_clean()


@pytest.mark.e2e
@pytest.mark.asyncio
async def test_public_control_plane_http_launch_with_separate_api_and_worker_on_k8s(tmp_path):
    """Verify public HTTP launch -> Temporal -> separate worker CLI -> retained K8s Pods,
    zero ExecutorConfig in history, child-owned env, Claim-Check spill, and B-04 UNKNOWN hold.
    """
    mongo_uri = os.environ.get("LUMORA_TEST_MONGO_URI", "mongodb://127.0.0.1:27018")
    redis_uri = os.environ.get("LUMORA_TEST_REDIS_URI", "redis://127.0.0.1:6380")
    db_name = f"lumora_m8_pub_{uuid.uuid4().hex[:8]}"
    task_queue = f"lumora-m8-pub-{uuid.uuid4().hex[:8]}"
    enc_key = Fernet.generate_key().decode()
    signing_key = f"m8-sep-proc-sign-{uuid.uuid4().hex}"
    mongo: AsyncMongoClient[dict[str, Any]] = AsyncMongoClient(mongo_uri)
    worker_proc: asyncio.subprocess.Process | None = None
    try:
        async with AsyncExitStack() as stack:
            k8s = await stack.enter_async_context(kubernetes_deployment.backend())
            t_client = await TemporalClient.connect(TEMPORAL_ENDPOINT)
            t_cfg = TemporalHostConfig(
                endpoint=TEMPORAL_ENDPOINT,
                task_queue=task_queue,
                invocation_timeout_seconds=120.0,
                invocation_heartbeat_timeout_seconds=None,
            )
            env_store_path = tmp_path / "worker-environments.sqlite"
            proxy_app = FastAPI()
            port = await stack.enter_async_context(serve_asgi_all_interfaces(proxy_app))
            gw_url = f"http://host.docker.internal:{port}"
            k8s_target = await stack.enter_async_context(
                k8s.configured((NetworkEndpoint("host.docker.internal", port),))
            )
            profiles_cfg = {"trusted-worker": ThreadRunnerConfig(), "k8s-sandbox": k8s_target}
            settings = PlatformSettings(
                host=t_cfg, storage=StorageKind.MONGO,
                authentication=AuthenticationKind.DEVELOPMENT, development_user="alice",
                mongo_uri=SecretStr(mongo_uri), mongo_database=db_name,
                redis_url=SecretStr(redis_uri), credential_encryption_key=SecretStr(enc_key),
                attempt_token_signing_key=SecretStr(signing_key), attempt_gateway_url=gw_url,
                execution_profiles=profiles_cfg, default_execution_profile="trusted-worker",
                environment_store_path=env_store_path,
            )
            services = await stack.enter_async_context(compose_platform(settings))
            app = create_app(
                authenticate=services.authenticate, catalog=services.catalog,
                resources=services.resources, resource_probe=services.resource_probe,
                programs=services.programs, program_publisher=services.program_publisher,
                occurrence_lookup=services.occurrence_lookup, event_lookup=services.event_lookup,
                budget_ledger=services.budget_ledger, admissions=services.admissions,
                execution_runner=services.execution_runner, policy=services.policy,
                attempt_gateway=services.attempt_gateway,
                envelope_provider=services.envelope_provider,
                remote_dispatcher=services.remote_dispatcher,
                execution_profiles=services.execution_profiles, host_ports=services.host_ports,
            )
            proxy_app.mount("/", app)

            worker_env = {
                **os.environ,
                "LUMORA_HOST": t_cfg.model_dump_json(),
                "LUMORA_STORAGE": "mongo",
                "LUMORA_AUTHENTICATION": "development",
                "LUMORA_DEVELOPMENT_USER": "alice",
                "LUMORA_MONGO_URI": mongo_uri,
                "LUMORA_MONGO_DATABASE": db_name,
                "LUMORA_REDIS_URL": redis_uri,
                "LUMORA_CREDENTIAL_ENCRYPTION_KEY": enc_key,
                "LUMORA_ATTEMPT_TOKEN_SIGNING_KEY": signing_key,
                "LUMORA_ATTEMPT_GATEWAY_URL": gw_url,
                "LUMORA_DEFAULT_EXECUTION_PROFILE": "trusted-worker",
                "LUMORA_ENVIRONMENT_STORE_PATH": str(env_store_path),
                "LUMORA_EXECUTION_PROFILES": json.dumps(
                    {k: v.model_dump(mode="json") for k, v in profiles_cfg.items()}
                ),
            }
            worker_proc = await asyncio.create_subprocess_exec(
                sys.executable, "-m", "lumora.bootstrap.http_cli", "worker",
                env=worker_env, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            )
            await asyncio.sleep(2.5)
            assert worker_proc.returncode is None, "Separate worker process exited early"

            forbidden_exec_cfg = (
                "kubeconfig_path", "service_account", "secret_mounts",
                "runner_type", "LUMORA_TEST_NAMESPACE", k8s_target.image,
            )
            async with httpx.AsyncClient(
                base_url=f"http://127.0.0.1:{port}", timeout=120.0
            ) as http:
                prof_resp = await http.get("/api/execution-profiles")
                assert prof_resp.status_code == 200
                assert {"trusted-worker", "k8s-sandbox"} <= {
                    p["name"] for p in prof_resp.json()["profiles"]
                }
                exec_id = await _run_retained_k8s_scenario(http, t_client, k8s)
                parent_exec_id, child_wfs = await _run_child_env_and_claim_check_scenario(
                    http, t_client, k8s
                )
                assert services.budget_ledger is not None
                await _run_cancel_unknown_hold_scenario(
                    http, t_client, k8s, services.budget_ledger
                )

            assert env_store_path.is_file()
            await replay_and_audit_workflows(
                t_client, [exec_id], forbidden_canaries=forbidden_exec_cfg
            )
            await replay_and_audit_workflows(
                t_client,
                [parent_exec_id, *child_wfs],
                forbidden_canaries=(*forbidden_exec_cfg, SPILL_EXPECTED_SHA256),
            )
    finally:
        if worker_proc is not None and worker_proc.returncode is None:
            worker_proc.terminate()
            with suppress(TimeoutError):
                await asyncio.wait_for(worker_proc.wait(), timeout=5.0)
            if worker_proc.returncode is None:
                worker_proc.kill()
                await worker_proc.wait()
        await mongo.drop_database(db_name)
        await mongo.close()
