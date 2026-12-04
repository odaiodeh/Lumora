"""Real v4 Resource .probe() against an actual FastMCP HTTP service through create_app."""

from support.server import api_process


async def test_v4_mcp_resource_probe_uses_real_mcp_http_service(secret_settings, tmp_path):
    async with api_process(
        secret_settings,
        tmp_path / "mcp.log",
        factory="support.mcp_service:create_app",
        health_path="/health",
    ) as mcp:
        endpoint = str(mcp.base_url).rstrip("/") + "/mcp"
        api_settings = secret_settings.model_copy(update={"allowed_egress_hosts": ("127.0.0.1",)})
        async with api_process(api_settings, tmp_path / "api.log") as api:
            created = await api.post(
                "/api/resources",
                json={
                    "type": "mcp.server@1",
                    "name": "Live MCP Evidence Server",
                    "config": {"url": endpoint},
                },
            )
            assert created.status_code == 201, created.text
            resource_id = created.json()["resource_id"]

            probed = await api.post(f"/api/resources/{resource_id}/probe")
            assert probed.status_code == 200, probed.text
            payload = probed.json()
            assert payload["status"] == "ok"
            assert set(payload["details"]["tool_names"]) == {
                "read_remote_evidence",
                "read_failure",
            }
