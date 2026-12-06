"""Importable Run Engine RE-09 worker helpers for Process & Temporal Zero-Vault tests."""

import asyncio
import os
import socket
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any
from uuid import UUID

import uvicorn
from runengine.coordination.ports import CoordinationOperations
from runengine.invocation.envelope import current_attempt_envelope
from runengine.invocation.models import InvocationRequest

from lumora.bootstrap.receiver import assert_zero_vault_environment
from lumora.executions.gateway import EgressProxyRequest, decode_attempt_envelope
from lumora.executions.gateway.adapters import GatewayHttpClient


class _NotifyingUvicornServer(uvicorn.Server):
    """Uvicorn server subclass exposing an asyncio.Event once sockets are bound and serving."""

    def __init__(self, config: uvicorn.Config) -> None:
        super().__init__(config)
        self.ready_event = asyncio.Event()

    async def startup(self, sockets: list[socket.socket] | None = None) -> None:
        await super().startup(sockets=sockets)
        self.ready_event.set()


@asynccontextmanager
async def serve_asgi_on_loopback(app: Any) -> AsyncIterator[str]:
    """Bind a FastAPI ASGI app on an ephemeral 127.0.0.1 port for real HTTP worker tests."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind(("127.0.0.1", 0))
    sock.listen(32)
    port = sock.getsockname()[1]
    server = _NotifyingUvicornServer(uvicorn.Config(app=app, log_level="error"))
    task = asyncio.create_task(server.serve(sockets=[sock]))
    try:
        await asyncio.wait_for(server.ready_event.wait(), timeout=5.0)
        yield f"http://127.0.0.1:{port}"
    finally:
        server.should_exit = True
        await task
        sock.close()


async def execute_live_gateway_secret_and_oauth_in_worker(
    *,
    label: str,
    secret_resource_id: str | None = None,
    jira_connection_id: str | None = None,
    expected_secret_len: int = 0,
) -> dict[str, Any]:
    """Redeem real static secret and/or OAuth proxy over loopback HTTP inside RE-09 worker."""
    assert_zero_vault_environment()
    raw = current_attempt_envelope()
    assert raw is not None, "Expected RE-09 attempt_envelope out-of-band"
    payload = decode_attempt_envelope(raw)
    token = payload.attempt_token.get_secret_value()
    env_dump = "\n".join(f"{k}={v}" for k, v in os.environ.items())
    redeemed_ok = False
    proxy_status = 0
    async with GatewayHttpClient(payload) as client:
        session = await client.verify_session()
        if secret_resource_id is not None:
            secret_resp = await client.redeem_secret(UUID(secret_resource_id), "api_key")
            redeemed_ok = len(secret_resp.value) == expected_secret_len and expected_secret_len > 0
        if jira_connection_id is not None:
            proxy_resp = await client.proxy_egress(
                EgressProxyRequest(
                    connection_id=UUID(jira_connection_id),
                    method="GET",
                    url="https://api.atlassian.com/ex/jira/cloud-9/rest/api/3/myself",
                )
            )
            proxy_status = proxy_resp.status_code
    return {
        "label": label,
        "execution_id": payload.execution_id,
        "attempt": session.attempt,
        "token_in_env": token in env_dump,
        "redeemed_ok": redeemed_ok,
        "proxy_status": proxy_status,
    }


async def run_temporal_re09_live_gateway_coordinator(
    operations: CoordinationOperations,
    input_data: dict[str, Any],
) -> dict[str, Any]:
    """Temporal CoordinationWorkflow redeeming canaries through live AttemptGateway."""
    req = InvocationRequest.create(
        execute_live_gateway_secret_and_oauth_in_worker,
        invocation_id=f"{operations.run_id}:live",
        kwargs={
            "label": str(input_data["label"]),
            "secret_resource_id": input_data.get("secret_resource_id"),
            "jira_connection_id": input_data.get("jira_connection_id"),
            "expected_secret_len": int(input_data.get("expected_secret_len", 0)),
        },
        max_attempts=1,
    )
    outcome = await operations.execute(req)
    return dict(outcome.unwrap())
