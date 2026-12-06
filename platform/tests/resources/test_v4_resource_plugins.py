"""Tests for all 8 ported M2 v4 Resource plugins, stateful FastMCP, SSH, OpenShift, and K-12."""

import ast
import json
from pathlib import Path
from uuid import uuid4

import httpx
import pytest
from mcp.server.fastmcp import FastMCP
from pydantic import ValidationError

from lumora.bootstrap.v4 import build_v4_catalog
from lumora.operations.host import (
    WorkspacePaths,
    network_environment,
)
from lumora.resources.adapters.http_pool import DestinationPolicy, HttpxClientPool
from lumora.resources.adapters.ssh_transport import SubprocessSshTransport
from lumora.resources.builder import ResourceDagBuilder
from lumora.resources.errors import DestinationDeniedError
from lumora.resources.library import ResourceLibraryService
from lumora.resources.probe import ResourceProbeService
from lumora.resources.store import InMemoryResourceStore
from lumora.sdk import (
    ChatMessage,
    ChatRole,
    HttpClientPool,
    PrincipalMode,
    ProbeStatus,
    SshCommandResult,
    SshTransport,
    SubprocessRunner,
    WorkspaceFiles,
    get_host_port_metadata,
)
from plugins.auth.plugin import StaticBearerAuthConfig, StaticHeaderAuthConfig
from plugins.mcp.plugin import McpServerConfig
from plugins.openai_compatible.plugin import OpenAICompatibleChatConfig
from plugins.openshift.plugin import OpenShiftToolSourceConfig

PLUGINS_ROOT = Path(__file__).resolve().parents[2] / "src/plugins"

V4_PLUGIN_FILES = (
    PLUGINS_ROOT / "auth/plugin.py",
    PLUGINS_ROOT / "openai/plugin.py",
    PLUGINS_ROOT / "openai_compatible/plugin.py",
    PLUGINS_ROOT / "gemini/plugin.py",
    PLUGINS_ROOT / "mcp/plugin.py",
    PLUGINS_ROOT / "retrieval/plugin.py",
    PLUGINS_ROOT / "ssh/plugin.py",
    PLUGINS_ROOT / "openshift/plugin.py",
)


def test_all_m2_v4_plugins_obey_k12_sdk_only_import_purity():
    """Every ported M2 capability plugin imports ONLY lumora.sdk (zero lumora.* internals)."""
    for path in V4_PLUGIN_FILES:
        assert path.exists(), f"Missing v4 plugin file: {path}"
        tree = ast.parse(path.read_text(), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert not (
                        alias.name == "lumora"
                        or (
                            alias.name.startswith("lumora.")
                            and not alias.name.startswith("lumora.sdk")
                        )
                    ), f"{path} imports forbidden internal module {alias.name!r}"
            elif isinstance(node, ast.ImportFrom) and node.module:
                assert not (
                    node.module == "lumora"
                    or (
                        node.module.startswith("lumora.")
                        and not node.module.startswith("lumora.sdk")
                    )
                ), f"{path} imports forbidden internal module {node.module!r}"


def test_plugin_security_validation_for_principal_mode_headers_and_openshift():
    # Static auth connectors MUST reject PrincipalMode.CALLER.
    with pytest.raises(ValidationError, match="PrincipalMode.OWNER"):
        StaticBearerAuthConfig(token="tok-1", principal_mode=PrincipalMode.CALLER)
    with pytest.raises(ValidationError, match="PrincipalMode.OWNER"):
        StaticHeaderAuthConfig(
            headers={"X-Key": "val"},
            principal_mode=PrincipalMode.CALLER,
        )

    # Credential-bearing extra_headers are rejected on MCP and OpenAI-compatible configs.
    with pytest.raises(ValidationError, match="auth: Ref"):
        McpServerConfig(url="https://mcp.example.test", extra_headers={"Authorization": "Bearer x"})
    with pytest.raises(ValidationError, match="auth: Ref"):
        OpenAICompatibleChatConfig(
            base_url="https://llm.example.test/v1",
            model="m1",
            extra_headers={"X-Api-Key": "secret"},
        )

    # OpenShift rejects invalid namespace and unimplemented verbs.
    with pytest.raises(ValidationError, match="RFC-1123"):
        OpenShiftToolSourceConfig(api_url="https://oc.example.test", namespace="../kube-system")
    with pytest.raises(ValidationError):
        OpenShiftToolSourceConfig(
            api_url="https://oc.example.test",
            namespace="dev",
            allowed_verbs=("describe",),  # type: ignore[arg-type]
        )


@pytest.mark.asyncio
async def test_all_eight_ported_resource_plugins_build_execute_and_probe():
    catalog = build_v4_catalog()
    captured_requests: list[tuple[str, str, dict[str, str], dict | None]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode()) if request.content else None
        captured_requests.append((request.method, str(request.url), dict(request.headers), body))
        url = str(request.url)
        path = request.url.path
        if path.endswith("/models") and "openai" in url:
            return httpx.Response(200, json={"data": [{"id": "gpt-5"}]})
        if path.endswith("/chat/completions"):
            return httpx.Response(
                200,
                json={
                    "model": "gpt-5",
                    "choices": [{"message": {"content": "hello-openai"}, "finish_reason": "stop"}],
                    "usage": {"prompt_tokens": 10, "completion_tokens": 5},
                },
            )
        if ":generateContent" in path:
            return httpx.Response(
                200,
                json={
                    "candidates": [
                        {"content": {"parts": [{"text": "hello-gemini"}]}, "finishReason": "STOP"}
                    ],
                    "usageMetadata": {"promptTokenCount": 7, "candidatesTokenCount": 3},
                },
            )
        if "/models/gemini-2.5-pro" in path:
            return httpx.Response(200, json={"name": "models/gemini-2.5-pro"})
        if path.endswith("/search.messages"):
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "messages": {
                        "matches": [
                            {
                                "ts": "123.45",
                                "text": "deployment succeeded",
                                "permalink": "https://slack.example/p1",
                                "channel": {"name": "ops"},
                            }
                        ]
                    },
                },
            )
        if path.endswith("/auth.test"):
            return httpx.Response(200, json={"ok": True, "team": "lumora-eng"})
        if path.endswith("/healthz"):
            return httpx.Response(200, text="ok")
        if "/pods/web-0/log" in path:
            return httpx.Response(200, text="2026-12-03 server ready\n")
        if "/api/v1/namespaces/dev/pods" in path:
            return httpx.Response(200, json={"items": [{"metadata": {"name": "web-0"}}]})
        return httpx.Response(404)

    ssh_calls: list[tuple[tuple[str, ...], float]] = []
    seen_key_files: list[Path] = []

    async def fake_ssh_runner(cmd: tuple[str, ...], timeout: float) -> SshCommandResult:
        ssh_calls.append((cmd, timeout))
        if "-i" in cmd:
            key_file = Path(cmd[cmd.index("-i") + 1])
            seen_key_files.append(key_file)
            assert key_file.exists()
            assert (key_file.stat().st_mode & 0o777) == 0o600
        return SshCommandResult(exit_code=0, stdout="linux-host\n", stderr="")

    store = InMemoryResourceStore()
    library = ResourceLibraryService(catalog, store)
    builder = ResourceDagBuilder(catalog, store, cipher=library.cipher)
    probe = ResourceProbeService(catalog, store, cipher=library.cipher)

    policy = DestinationPolicy(
        allowed_hosts=frozenset(
            {
                "api.openai.com",
                "vllm.local",
                "generativelanguage.googleapis.com",
                "slack.com",
                "api.oc.local",
                "sandbox-ssh.local",
            }
        )
    )

    ssh_transport = SubprocessSshTransport(
        destination_policy=policy,
        sandbox_enabled=True,
        resolve_dns=False,
        runner=fake_ssh_runner,
    )

    async with HttpxClientPool(
        transport=httpx.MockTransport(handler),
        destination_policy=policy,
    ) as pool:
        host_ports: dict[str, object] = {
            get_host_port_metadata(HttpClientPool).key: pool,
            get_host_port_metadata(SshTransport).key: ssh_transport,
        }

        bearer = await library.create(
            "u1",
            type_key="auth.static_bearer@1",
            name="Bearer",
            config={"token": "sk-test-123"},
        )
        hdr = await library.create(
            "u1",
            type_key="auth.static_headers@1",
            name="Header",
            config={"headers": {"x-goog-api-key": "gem-key"}},
        )
        oai = await library.create(
            "u1",
            type_key="openai.chat@1",
            name="OpenAI",
            config={"auth": str(bearer.resource_id), "model": "gpt-5"},
        )
        compat = await library.create(
            "u1",
            type_key="openai_compatible.chat@1",
            name="Compat",
            config={
                "base_url": "https://vllm.local/v1",
                "model": "llama-3",
                "auth": str(bearer.resource_id),
            },
        )
        gem = await library.create(
            "u1",
            type_key="gemini.chat@1",
            name="Gemini",
            config={"auth": str(hdr.resource_id)},
        )
        slack = await library.create(
            "u1",
            type_key="retrieval.slack@1",
            name="Slack",
            config={"auth": str(bearer.resource_id), "channel_ids": ["C123"]},
        )
        oc = await library.create(
            "u1",
            type_key="openshift.exec@1",
            name="OpenShift",
            config={
                "api_url": "https://api.oc.local",
                "namespace": "dev",
                "auth": str(bearer.resource_id),
            },
        )
        ssh_res = await library.create(
            "u1",
            type_key="ssh.exec@1",
            name="SSH",
            config={
                "host": "sandbox-ssh.local",
                "port": 2222,
                "username": "ops",
                "private_key": "-----BEGIN PRIVATE KEY-----\nfake\n-----END PRIVATE KEY-----",
                "allowed_commands": ["uname"],
            },
        )

        # OpenAI: preserves name & tool_call_id!
        async with builder.build_resource(
            oai.resource_id, host_ports=host_ports, owner_id="u1"
        ) as m:
            resp = await m.complete(
                (
                    ChatMessage(role=ChatRole.USER, content="hi", name="alice"),
                    ChatMessage(
                        role=ChatRole.TOOL, content="42", name="calc", tool_call_id="call_1"
                    ),
                )
            )
            assert resp.content == "hello-openai"
        last_oai_body = captured_requests[-1][3]
        assert last_oai_body is not None
        assert last_oai_body["messages"][0]["name"] == "alice"
        assert last_oai_body["messages"][1]["tool_call_id"] == "call_1"

        # OpenAI-compatible
        async with builder.build_resource(
            compat.resource_id, host_ports=host_ports, owner_id="u1"
        ) as m:
            resp = await m.complete((ChatMessage(role=ChatRole.USER, content="hi"),))
            assert resp.content == "hello-openai"

        # Gemini: maps SYSTEM -> systemInstruction and TOOL -> functionResponse!
        async with builder.build_resource(
            gem.resource_id, host_ports=host_ports, owner_id="u1"
        ) as m:
            resp = await m.complete(
                (
                    ChatMessage(role=ChatRole.SYSTEM, content="Be concise"),
                    ChatMessage(role=ChatRole.USER, content="hi"),
                    ChatMessage(role=ChatRole.TOOL, content="ok", name="lookup"),
                )
            )
            assert resp.content == "hello-gemini"
            with pytest.raises(ValueError, match="tool name or tool_call_id"):
                await m.complete((ChatMessage(role=ChatRole.TOOL, content="missing-name"),))
        gem_body = captured_requests[-1][3]
        assert gem_body is not None
        assert gem_body["systemInstruction"] == {"parts": [{"text": "Be concise"}]}
        assert gem_body["contents"][1]["parts"][0]["functionResponse"]["name"] == "lookup"

        # Slack retriever
        async with builder.build_resource(
            slack.resource_id, host_ports=host_ports, owner_id="u1"
        ) as ret:
            docs = await ret.retrieve("deploy", limit=3)
            assert len(docs) == 1 and docs[0].content == "deployment succeeded"

        # OpenShift: distinct get vs logs + path-traversal/disallowed-kind rejection!
        async with builder.build_resource(
            oc.resource_id, host_ports=host_ports, owner_id="u1"
        ) as src:
            get_res = await src.call_tool("oc_exec", {"verb": "get", "resource": "pods"})
            assert (
                not get_res.is_error and get_res.output["items"][0]["metadata"]["name"] == "web-0"
            )
            log_res = await src.call_tool(
                "oc_exec",
                {"verb": "logs", "resource": "pods", "name": "web-0", "tail_lines": 50},
            )
            assert not log_res.is_error and "server ready" in str(log_res.output)
            assert "/pods/web-0/log?tailLines=50" in captured_requests[-1][1]
            # Traversal and non-allowlisted resources MUST be rejected!
            trav = await src.call_tool("oc_exec", {"verb": "get", "resource": "../secrets"})
            assert trav.is_error
            bad_name = await src.call_tool(
                "oc_exec", {"verb": "get", "resource": "pods", "name": "../secrets"}
            )
            assert bad_name.is_error
            bad_verb = await src.call_tool("oc_exec", {"verb": "delete", "resource": "pods"})
            assert bad_verb.is_error

        # SSH: executes allowed command via sandboxed SshTransport, cleans temp key, denies others.
        async with builder.build_resource(
            ssh_res.resource_id, host_ports=host_ports, owner_id="u1"
        ) as src:
            ok_ssh = await src.call_tool("ssh_exec", {"command": "uname -a"})
            assert not ok_ssh.is_error
            assert ok_ssh.output["stdout"] == "linux-host\n"
            assert len(seen_key_files) == 1 and not seen_key_files[0].exists()
            denied_cmd = await src.call_tool("ssh_exec", {"command": "rm -rf /"})
            assert denied_cmd.is_error
            denied_meta = await src.call_tool("ssh_exec", {"command": "uname; id"})
            assert denied_meta.is_error

        # Probe all HTTP-backed resources cleanly.
        for rid in (
            bearer.resource_id,
            hdr.resource_id,
            oai.resource_id,
            gem.resource_id,
            slack.resource_id,
            oc.resource_id,
        ):
            res = await probe.probe_saved(rid, owner_id="u1", host_ports=host_ports)
            assert res.status is ProbeStatus.OK, f"Probe failed for {rid}: {res}"

    # Non-sandboxed SSH transport refuses execution fail-closed; confinement blocks bad hosts.
    unsandboxed = SubprocessSshTransport(
        destination_policy=policy,
        sandbox_enabled=False,
        resolve_dns=False,
    )
    with pytest.raises(PermissionError, match="sandboxed"):
        await unsandboxed.execute(
            host="sandbox-ssh.local", port=22, username="ops", argv=("uname",)
        )
    with pytest.raises(DestinationDeniedError):
        await ssh_transport.check_connectivity("169.254.169.254", 22)


@pytest.mark.asyncio
async def test_mcp_v4_works_against_real_stateful_fastmcp_and_survives_resource_edits():
    """Real stateful FastMCP (stateless_http=False) handshake, tool call, cleanup, and edits."""
    evidence = f"evidence-{uuid4().hex}"
    calls: list[str] = []
    server = FastMCP(
        "StatefulEvidence", stateless_http=False, json_response=True, log_level="ERROR"
    )

    @server.tool()
    async def read_remote_evidence() -> dict[str, str]:
        calls.append("read_remote_evidence")
        return {"evidence": evidence, "source": "stateful-fastmcp"}

    @server.tool()
    async def read_failure() -> str:
        raise RuntimeError("private-mcp-internal-secret")

    mcp_app = server.streamable_http_app()
    catalog = build_v4_catalog()
    store = InMemoryResourceStore()
    library = ResourceLibraryService(catalog, store)
    builder = ResourceDagBuilder(catalog, store, cipher=library.cipher)
    probe = ResourceProbeService(catalog, store, cipher=library.cipher)

    policy = DestinationPolicy(allowed_hosts=frozenset({"127.0.0.1"}))

    # Enter FastMCP's ASGI lifespan so its stateful StreamableHTTPSessionManager runs!
    async with server.session_manager.run():
        async with HttpxClientPool(
            transport=httpx.ASGITransport(app=mcp_app),
            destination_policy=policy,
        ) as pool:
            host_ports = {get_host_port_metadata(HttpClientPool).key: pool}

            saved = await library.create(
                "alice",
                type_key="mcp.server@1",
                name="Stateful MCP",
                config={"url": "http://127.0.0.1:8000/mcp"},
            )

            # Live probe against stateful FastMCP succeeds and cleans up session.
            p = await probe.probe_saved(saved.resource_id, owner_id="alice", host_ports=host_ports)
            assert p.status is ProbeStatus.OK, p.message
            assert set(p.details["tool_names"]) == {"read_remote_evidence", "read_failure"}

            # Build ToolSource, execute Turn 1, edit saved resource, verify Turn 2 STILL succeeds
            # on the pinned session while a fresh probe observes the edited config!
            async with builder.build_resource(
                saved.resource_id, host_ports=host_ports, owner_id="alice"
            ) as src:
                tools = await src.list_tools()
                assert {t.name for t in tools} == {"read_remote_evidence", "read_failure"}
                turn1 = await src.call_tool("read_remote_evidence", {})
                assert not turn1.is_error
                assert turn1.output == {"evidence": evidence, "source": "stateful-fastmcp"}

                # Edit saved resource while active session is live (ported session test).
                edited = await library.update(
                    saved.resource_id,
                    "alice",
                    config={"url": "http://127.0.0.1:8000/nonexistent"},
                    expected_version=1,
                )
                assert edited.version == 2

                # Turn 2 on the existing pinned session STILL succeeds!
                turn2 = await src.call_tool("read_remote_evidence", {})
                assert not turn2.is_error
                assert turn2.output == {"evidence": evidence, "source": "stateful-fastmcp"}

                err = await src.call_tool("read_failure", {})
                assert err.is_error
                assert "private-mcp-internal-secret" not in (err.error_message or "")

            assert calls == ["read_remote_evidence", "read_remote_evidence"]

            # Fresh probe after the edit sees the updated v2 URL and fails!
            failed_probe = await probe.probe_saved(
                saved.resource_id, owner_id="alice", host_ports=host_ports
            )
            assert failed_probe.status is ProbeStatus.FAILED


@pytest.mark.asyncio
async def test_moved_host_capabilities_in_lumora_operations_host(tmp_path: Path):
    import hashlib
    import os

    from lumora.sdk import is_host_port

    ws = WorkspacePaths(tmp_path)
    root_exec = "exec-123"
    prefix = hashlib.sha256(root_exec.encode()).hexdigest()
    dir_fd, name = ws.parent(f"{prefix}/hello.txt", root_exec, create=True)
    os.close(dir_fd)
    assert name == "hello.txt"
    with pytest.raises(PermissionError):
        ws.parent(f"{prefix}/../escape.txt", root_exec, create=False)
    assert is_host_port(WorkspaceFiles)
    assert is_host_port(SubprocessRunner)
    env = network_environment({"HTTPS_PROXY": "http://proxy:8080", "SECRET_KEY": "drop"})
    assert env == {"HTTPS_PROXY": "http://proxy:8080"}
