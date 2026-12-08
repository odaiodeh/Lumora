"""Zero-Vault remote receiver & coordinator helpers for M8 matrix, isolation & cleanup tests."""

import base64
import hashlib
import json
import os
import platform
import socket
import tempfile
from importlib.util import find_spec
from pathlib import Path
from typing import Any
from uuid import UUID

import httpx
from runengine.coordination import OwnedEnvironment, RunRequest
from runengine.coordination.ports import CoordinationOperations
from runengine.coordination.targets import EnvironmentTarget
from runengine.invocation.envelope import current_attempt_envelope
from runengine.invocation.models import InvocationRequest
from runengine.invocation.profiles import ProfileTarget

from lumora.bootstrap.receiver import assert_zero_vault_environment
from lumora.executions.gateway import (
    EgressProxyRequest,
    decode_attempt_envelope,
)
from lumora.executions.gateway.adapters import GatewayHttpClient
from lumora.executions.gateway.models import GatewayEventItem
from lumora.operations import TaintRedactor


def _default_workspace_dir(suffix: str) -> str:
    return str(Path(tempfile.gettempdir()) / suffix)


def _profile_target(profile_name: Any) -> ProfileTarget | None:
    if not isinstance(profile_name, str) or not profile_name:
        return None
    return ProfileTarget(name=profile_name)


def _runtime_facts() -> dict[str, Any]:
    marker_path = Path("/opt/lumora-e2e-receiver")
    return {
        "system": platform.system(),
        "hostname": socket.gethostname(),
        "pid": os.getpid(),
        "image_marker": marker_path.read_text(encoding="utf-8").strip()
        if marker_path.is_file()
        else None,
        "namespace": os.environ.get("LUMORA_TEST_NAMESPACE"),
        "pymongo_installed": find_spec("pymongo") is not None,
        "redis_installed": find_spec("redis") is not None,
    }


async def remote_env_step(
    *,
    action: str,
    rel_path: str = "state.txt",
    content: str = "",
    workspace_dir: str | None = None,
) -> dict[str, Any]:
    """Execute one step inside a local or remote environment (write, append, read, or fail)."""
    assert_zero_vault_environment()
    root = Path(workspace_dir or _default_workspace_dir("lumora-m8-env"))
    root.mkdir(parents=True, exist_ok=True)
    target = root / rel_path
    if action == "write":
        target.write_text(content, encoding="utf-8")
        value = content
    elif action == "append":
        existing = target.read_text(encoding="utf-8") if target.is_file() else ""
        value = existing + content
        target.write_text(value, encoding="utf-8")
    elif action == "read":
        value = target.read_text(encoding="utf-8") if target.is_file() else ""
    elif action == "fail":
        target.write_text(content or "failed-step", encoding="utf-8")
        raise RuntimeError(f"Intentional adverse failure after writing {rel_path}")
    else:
        raise ValueError(f"Unknown action: {action!r}")
    return {**_runtime_facts(), "action": action, "rel_path": rel_path, "value": value}


async def remote_zero_vault_gateway_probe(
    *,
    label: str,
    secret_resource_id: str | None = None,
    connection_id: str | None = None,
    egress_url: str | None = None,
    issue_artifact_grant: bool = False,
    expected_secret_len: int = 0,
    echo_secret_for_redaction_test: bool = False,
    fail_after_deliverable: bool = False,
) -> dict[str, Any]:
    """Verify RE-09 attempt_envelope, live AttemptGateway, EgressAuthProxy, taint & deliverable."""
    assert_zero_vault_environment()
    raw = current_attempt_envelope()
    assert raw is not None, "Missing out-of-band RE-09 attempt_envelope in remote receiver"
    payload = decode_attempt_envelope(raw)
    token = payload.attempt_token.get_secret_value()
    env_dump = "\n".join(f"{k}={v}" for k, v in os.environ.items())
    redactor = TaintRedactor((token,))

    redeemed_ok = False
    secret_value = ""
    proxy_status = 0
    proxy_body = ""
    artifact_grant_id: str | None = None
    published_artifact_id: str | None = None

    async with GatewayHttpClient(payload) as client:
        session = await client.verify_session()
        if secret_resource_id is not None:
            secret_resp = await client.redeem_secret(UUID(secret_resource_id), "api_key")
            secret_value = secret_resp.value
            redactor.register(secret_value)
            redeemed_ok = len(secret_value) == expected_secret_len and expected_secret_len > 0
        if connection_id is not None and egress_url is not None:
            proxy_resp = await client.proxy_egress(
                EgressProxyRequest(
                    connection_id=UUID(connection_id),
                    method="GET",
                    url=egress_url,
                )
            )
            proxy_status = proxy_resp.status_code
            decoded_body = base64.b64decode(proxy_resp.body_b64).decode("utf-8", errors="replace")
            proxy_body = redactor.redact_text(decoded_body)
        if issue_artifact_grant:
            cred = await client.issue_workflow_credential("artifact@1")
            artifact_grant_id = cred.purpose
            redactor.register(cred.token)
            deliverable_bytes = f"m8-deliverable:{label}".encode()
            art_meta = {
                "key": f"deliverables/{label}.txt",
                "namespace": f"execution:{payload.root_execution_id}",
                "name": f"{label}.txt",
                "media_type": "text/plain",
                "sha256": hashlib.sha256(deliverable_bytes).hexdigest(),
                "size_bytes": len(deliverable_bytes),
            }
            async with httpx.AsyncClient(timeout=15.0) as art_http:
                art_resp = await art_http.post(
                    f"{payload.gateway_url.rstrip('/')}/api/artifacts",
                    headers={
                        "Authorization": f"Bearer {cred.token}",
                        "X-Artifact-Metadata": json.dumps(art_meta),
                        "Content-Type": "text/plain",
                    },
                    content=deliverable_bytes,
                )
                assert art_resp.status_code == 201, art_resp.text
                published_artifact_id = str(art_resp.json()["reference"]["artifact_id"])
            await client.emit_events(
                (
                    GatewayEventItem(
                        event_type="deliverable.retained",
                        payload={
                            "label": label,
                            "artifact_id": published_artifact_id,
                            "secret_probe": secret_value,
                            "token_probe": token,
                        },
                    ),
                )
            )

    if fail_after_deliverable:
        raise RuntimeError(
            redactor.redact_text(
                f"Adverse failure after retaining deliverable {artifact_grant_id} "
                f"leaked_token={token} leaked_secret={secret_value}"
            )
        )

    raw_echo = (
        f"token={token} secret={secret_value}" if echo_secret_for_redaction_test else "clean"
    )
    return {
        **_runtime_facts(),
        "label": label,
        "execution_id": payload.execution_id,
        "attempt": session.attempt,
        "placement": session.placement.value,
        "token_in_env": token in env_dump,
        "redeemed_ok": redeemed_ok,
        "proxy_status": proxy_status,
        "proxy_body": proxy_body,
        "artifact_grant_id": artifact_grant_id,
        "artifact_id": published_artifact_id,
        "redacted_echo": redactor.redact_text(raw_echo),
    }


async def run_matrix_single_step_coordinator(
    operations: CoordinationOperations,
    payload: dict[str, Any],
) -> dict[str, Any]:
    """Run one operation step on an opaque ProfileTarget across Local or Temporal."""
    target = _profile_target(payload.get("profile_name"))
    req = InvocationRequest.create(
        remote_env_step,
        invocation_id=f"{operations.run_id}:step",
        kwargs={
            "action": str(payload.get("action", "write")),
            "rel_path": str(payload.get("rel_path", "matrix.txt")),
            "content": str(payload.get("content", "ok")),
            "workspace_dir": payload.get("workspace_dir"),
        },
        max_attempts=1,
    )
    outcome = await operations.execute(req, target=target)
    return dict(outcome.unwrap())


async def run_child_borrowed_env_coordinator(
    operations: CoordinationOperations,
    payload: dict[str, Any],
) -> dict[str, Any]:
    """Child coordinator using borrowed parent env + own shorter-lived scratch env."""
    ws = str(payload["workspace_dir"])
    scratch_dir = str(payload["scratch_dir"])
    should_fail = bool(payload.get("should_fail", False))
    borrowed_target = EnvironmentTarget(name="workspace")
    scratch_target = EnvironmentTarget(name="scratch")

    scratch_res = (
        await operations.execute(
            InvocationRequest.create(
                remote_env_step,
                invocation_id=f"{operations.run_id}:scratch",
                kwargs={
                    "action": "write",
                    "rel_path": "scratch.txt",
                    "content": "child-owned-scratch",
                    "workspace_dir": scratch_dir,
                },
                max_attempts=1,
            ),
            target=scratch_target,
        )
    ).unwrap()

    if should_fail:
        (
            await operations.execute(
                InvocationRequest.create(
                    remote_env_step,
                    invocation_id=f"{operations.run_id}:borrow-fail",
                    kwargs={
                        "action": "fail",
                        "rel_path": "failed_child.txt",
                        "content": "child-failed-marker",
                        "workspace_dir": ws,
                    },
                    max_attempts=1,
                ),
                target=borrowed_target,
            )
        ).unwrap()

    borrowed_res = (
        await operations.execute(
            InvocationRequest.create(
                remote_env_step,
                invocation_id=f"{operations.run_id}:borrow-append",
                kwargs={
                    "action": "append",
                    "rel_path": "shared.txt",
                    "content": "+child",
                    "workspace_dir": ws,
                },
                max_attempts=1,
            ),
            target=borrowed_target,
        )
    ).unwrap()
    return {"scratch": scratch_res, "borrowed": borrowed_res}


async def run_parent_shared_env_coordinator(
    operations: CoordinationOperations,
    payload: dict[str, Any],
) -> dict[str, Any]:
    """Parent owning 'workspace': multi-step reuse, child import + borrower non-deletion."""
    ws = str(payload["workspace_dir"])
    scratch_dir = str(payload["scratch_dir"])
    child_target = _profile_target(payload["child_scratch_profile"])
    assert child_target is not None
    env_target = EnvironmentTarget(name="workspace")

    step1 = (
        await operations.execute(
            InvocationRequest.create(
                remote_env_step,
                invocation_id=f"{operations.run_id}:parent-1",
                kwargs={
                    "action": "write",
                    "rel_path": "shared.txt",
                    "content": "parent-1",
                    "workspace_dir": ws,
                },
                max_attempts=1,
            ),
            target=env_target,
        )
    ).unwrap()

    step2 = (
        await operations.execute(
            InvocationRequest.create(
                remote_env_step,
                invocation_id=f"{operations.run_id}:parent-2",
                kwargs={
                    "action": "append",
                    "rel_path": "shared.txt",
                    "content": "+parent-2",
                    "workspace_dir": ws,
                },
                max_attempts=1,
            ),
            target=env_target,
        )
    ).unwrap()

    child_ok_handle = await operations.start_child(
        RunRequest.create(
            run_child_borrowed_env_coordinator,
            run_id=f"{operations.run_id}-child-ok",
            input={
                "workspace_dir": ws,
                "scratch_dir": scratch_dir,
                "should_fail": False,
            },
            environments={"scratch": OwnedEnvironment(target=child_target)},
        ),
        key="child-ok",
        environment_imports={"workspace": "workspace"},
    )
    child_ok = await child_ok_handle.result()

    child_fail_handle = await operations.start_child(
        RunRequest.create(
            run_child_borrowed_env_coordinator,
            run_id=f"{operations.run_id}-child-fail",
            input={
                "workspace_dir": ws,
                "scratch_dir": scratch_dir,
                "should_fail": True,
            },
            environments={"scratch": OwnedEnvironment(target=child_target)},
        ),
        key="child-fail",
        environment_imports={"workspace": "workspace"},
    )
    child_failed = False
    try:
        await child_fail_handle.result()
    except Exception:
        child_failed = True

    step3 = (
        await operations.execute(
            InvocationRequest.create(
                remote_env_step,
                invocation_id=f"{operations.run_id}:parent-3",
                kwargs={
                    "action": "read",
                    "rel_path": "shared.txt",
                    "workspace_dir": ws,
                },
                max_attempts=1,
            ),
            target=env_target,
        )
    ).unwrap()

    return {
        "step1": step1,
        "step2": step2,
        "child_ok": child_ok,
        "child_failed": child_failed,
        "step3": step3,
    }


async def run_zero_vault_remote_coordinator(
    operations: CoordinationOperations,
    payload: dict[str, Any],
) -> dict[str, Any]:
    """Coordinate a real Zero-Vault RE-09 probe on a remote target (K8s or OpenShell)."""
    target = _profile_target(payload.get("profile_name"))
    req = InvocationRequest.create(
        remote_zero_vault_gateway_probe,
        invocation_id=f"{operations.run_id}:zv",
        kwargs={
            "label": str(payload["label"]),
            "secret_resource_id": payload.get("secret_resource_id"),
            "connection_id": payload.get("connection_id"),
            "egress_url": payload.get("egress_url"),
            "issue_artifact_grant": bool(payload.get("issue_artifact_grant", False)),
            "expected_secret_len": int(payload.get("expected_secret_len", 0)),
            "echo_secret_for_redaction_test": bool(
                payload.get("echo_secret_for_redaction_test", False)
            ),
            "fail_after_deliverable": bool(payload.get("fail_after_deliverable", False)),
        },
        max_attempts=1,
    )
    outcome = await operations.execute(req, target=target)
    return dict(outcome.unwrap())
