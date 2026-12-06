"""Integration tests for HTTP Operation plugins (HttpxClientPool) and /api/callables ASGI."""

import json
from typing import Any

import httpx
import pytest
from pydantic import ValidationError

from lumora.api.app import create_app
from lumora.bootstrap.v4 import build_v4_catalog
from lumora.operations import OperationInvoker, OperationValidationError
from lumora.resources.adapters.http_pool import DestinationPolicy, HttpxClientPool
from lumora.resources.adapters.secret_cipher import FernetSecretCipher
from lumora.resources.builder import ResourceDagBuilder
from lumora.resources.library import ResourceLibraryService
from lumora.resources.store import InMemoryResourceStore
from lumora.sdk import CallInfo, ReconcileOutcome
from lumora.services.identity.domain import Identity
from plugins.web.plugin import WebOperationConfig

pytestmark = pytest.mark.integration


@pytest.mark.asyncio
async def test_web_origin_pinning_github_actions_and_a2a_reconcile():
    catalog = build_v4_catalog()
    cipher = FernetSecretCipher()
    store = InMemoryResourceStore()
    lib = ResourceLibraryService(catalog, store, cipher=cipher)
    bearer = await lib.create(
        "alice",
        type_key="auth.static_bearer@1",
        name="gh-token",
        config={"token": "ghp-test-token-12345"},
    )
    with pytest.raises(ValidationError, match="allowed_origins"):
        WebOperationConfig(auth=bearer.resource_id)

    def _handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/echo":
            return httpx.Response(200, json={"ok": True})
        if request.url.path.endswith("/dispatches"):
            return httpx.Response(204)
        if request.url.path.endswith("/runs"):
            return httpx.Response(
                200,
                json={
                    "workflow_runs": [{"id": 77, "display_title": "deploy [lumora-intent:i-42]"}]
                },
            )
        if request.url.path == "/a2a":
            body = json.loads(request.content.decode())
            res_id = "wrong-id" if body["params"]["id"] == "t-mismatch" else body["params"]["id"]
            return httpx.Response(
                200,
                json={
                    "jsonrpc": "2.0",
                    "id": body["id"],
                    "result": {"id": res_id, "status": {"state": "completed"}, "artifacts": ["ok"]},
                },
            )
        return httpx.Response(404)

    policy = DestinationPolicy(allow_private_networks=True)
    async with HttpxClientPool(
        destination_policy=policy, transport=httpx.MockTransport(_handler)
    ) as pool:
        invoker = OperationInvoker(
            catalog, store, dag_builder=ResourceDagBuilder(catalog, store, cipher=cipher)
        )
        hp = {"lumora.host.http_pool@1": pool}
        call = CallInfo(root_execution_id="r1", execution_id="e1", call_key="k1")

        web_cfg = {"auth": str(bearer.resource_id), "allowed_origins": ["https://service.local"]}
        fetch = await invoker.invoke(
            "web.fetch@1",
            config=web_cfg,
            input_data={"url": "https://service.local/echo"},
            call=call,
            owner_id="alice",
            host_ports=hp,
        )
        assert fetch.output["status_code"] == 200
        with pytest.raises(Exception, match="allowed_origins"):
            await invoker.invoke(
                "web.fetch@1",
                config=web_cfg,
                input_data={"url": "https://evil.local/echo"},
                call=call,
                owner_id="alice",
                host_ports=hp,
            )

        gh_cfg = {
            "auth": str(bearer.resource_id),
            "owner": "acme",
            "repo": "app",
            "api_base_url": "https://service.local",
        }
        with pytest.raises(OperationValidationError):
            await invoker.invoke(
                "github_actions.dispatch@1",
                config=gh_cfg,
                input_data={"workflow_id": "../evil", "ref": "main", "intent_id": "i-42"},
                call=call,
                owner_id="alice",
                host_ports=hp,
            )
        gh_in = {"workflow_id": "ci.yml", "ref": "main", "intent_id": "i-42"}
        gh_rec = await invoker.reconcile(
            "github_actions.dispatch@1",
            config=gh_cfg,
            input_data=gh_in,
            call=call,
            owner_id="alice",
            host_ports=hp,
        )
        assert gh_rec.outcome is ReconcileOutcome.SUCCEEDED and gh_rec.output["run_id"] == 77

        a2a_cfg = {"endpoint_url": "https://service.local/a2a"}
        ok_rec = await invoker.reconcile(
            "a2a.invoke@1",
            config=a2a_cfg,
            input_data={"task_id": "t-1", "message": "hi"},
            call=call,
            owner_id="alice",
            host_ports=hp,
        )
        assert ok_rec.outcome is ReconcileOutcome.SUCCEEDED
        bad_rec = await invoker.reconcile(
            "a2a.invoke@1",
            config=a2a_cfg,
            input_data={"task_id": "t-mismatch", "message": "hi"},
            call=call,
            owner_id="alice",
            host_ports=hp,
        )
        assert bad_rec.outcome is ReconcileOutcome.STILL_UNKNOWN


@pytest.mark.asyncio
async def test_callables_and_operations_api_discovery_and_shape_evaluation():
    catalog = build_v4_catalog()

    async def _auth(_request: Any) -> Identity:
        return Identity.user("alice")

    app = create_app(authenticate=_auth, catalog=catalog)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        resp = await client.get("/api/callables", params={"contract": "agents.response@1"})
        assert resp.status_code == 200
        assert {item["key"] for item in resp.json()} == {
            "agents.run@1",
            "agents.deep@1",
            "agents.loop@1",
        }
        shape_default = await client.post("/api/operations/codex.run@1/shape", json={"config": {}})
        assert shape_default.status_code == 200
        assert "lumora.host.workspace@1" in shape_default.json()["required_host_ports"]
        bad_ref = await client.post(
            "/api/operations/codex.run@1/shape",
            json={"config": {"output_schema": {"$ref": "#/$defs/missing"}}},
        )
        assert bad_ref.status_code == 422
        literal_ref_prop = await client.post(
            "/api/operations/codex.run@1/shape",
            json={
                "config": {
                    "output_schema": {"type": "object", "properties": {"$ref": {"type": "string"}}}
                }
            },
        )
        assert literal_ref_prop.status_code == 200
