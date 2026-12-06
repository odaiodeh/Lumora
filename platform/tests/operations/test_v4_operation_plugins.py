"""Pure unit tests for M3 Operation plugins and K-12 import purity (zero HTTP/DB SDKs)."""

import ast
import base64
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest
from pydantic import BaseModel, ConfigDict, JsonValue

from lumora.bootstrap.v4 import build_v4_catalog
from lumora.operations import (
    ExecutionPlacement,
    LocalOperationContext,
    MediationContainmentError,
    OperationInvoker,
    OperationValidationError,
)
from lumora.operations.host import LocalSubprocessRunner, LocalWorkspaceFiles
from lumora.resources.adapters.secret_cipher import FernetSecretCipher
from lumora.resources.builder import ResourceDagBuilder
from lumora.resources.library import ResourceLibraryService
from lumora.resources.store import InMemoryResourceStore
from lumora.sdk import (
    ApprovalDecision,
    ApprovalRequest,
    CallInfo,
    ChatMessage,
    ChatModel,
    ChatResponse,
    ChatToolCall,
    Effects,
    Mediation,
    Plugin,
    ReconcileOutcome,
    ToolCallResult,
    ToolDefinition,
    ToolSource,
    resource_type,
)
from plugins.human_review.plugin import ReviewDecisionLedger

pytestmark = pytest.mark.unit

PLUGINS_ROOT = Path(__file__).resolve().parents[2] / "src/plugins"

CAPABILITY_PLUGINS = ("web", "git", "github_actions", "codex", "claude", "a2a", "agents")
BRIDGE_PLUGINS = {
    "artifacts": "lumora.services.artifacts.contracts",
    "human_review": "lumora.services.reviews.contracts",
    "verification": "lumora.services.verification.contracts",
}


def test_m3_plugins_obey_k12_purity_and_deep_agent_deleted():
    """Capability plugins import ONLY lumora.sdk; bridges only narrow contracts; no deep_agent."""
    assert not (PLUGINS_ROOT / "deep_agent").exists()
    for name in CAPABILITY_PLUGINS:
        path = PLUGINS_ROOT / name / "plugin.py"
        tree = ast.parse(path.read_text(), filename=str(path))
        for node in ast.walk(tree):
            mods = (
                [a.name for a in node.names]
                if isinstance(node, ast.Import)
                else ([node.module] if isinstance(node, ast.ImportFrom) and node.module else [])
            )
            for mod in mods:
                if mod == "lumora" or mod.startswith("lumora."):
                    assert mod == "lumora.sdk" or mod.startswith("lumora.sdk."), (name, mod)
    for name, allowed in BRIDGE_PLUGINS.items():
        path = PLUGINS_ROOT / name / "plugin.py"
        tree = ast.parse(path.read_text(), filename=str(path))
        for node in ast.walk(tree):
            mods = (
                [a.name for a in node.names]
                if isinstance(node, ast.Import)
                else ([node.module] if isinstance(node, ast.ImportFrom) and node.module else [])
            )
            for mod in mods:
                if mod == "lumora" or mod.startswith("lumora."):
                    assert mod == "lumora.sdk" or mod.startswith("lumora.sdk.") or mod == allowed, (
                        name,
                        mod,
                    )


@pytest.mark.asyncio
async def test_git_and_coding_agents_stdin_and_sandbox(tmp_path: Path):
    catalog = build_v4_catalog()
    invoker = OperationInvoker(catalog, InMemoryResourceStore())
    runner = LocalSubprocessRunner(workspace_root=tmp_path)
    ws = LocalWorkspaceFiles(tmp_path, "root-git")
    hp = {
        "lumora.host.subprocess@1": runner,
        "lumora.host.workspace@1": ws,
        "human_review.decision_store@1": ReviewDecisionLedger(),
    }
    call = CallInfo(root_execution_id="root-git", execution_id="e-git", call_key="k-git")

    repo = tmp_path / "repo"
    repo.mkdir()
    assert (await runner.run(("git", "init", "-b", "main"), cwd=str(repo))).exit_code == 0
    (repo / "README.md").write_text("v1\n", encoding="utf-8")
    commit_out = await invoker.invoke(
        "git.commit@1",
        config={},
        input_data={"repo_path": str(repo), "message": "init", "intent_id": "intent-init-1"},
        call=call,
        owner_id="alice",
        host_ports=hp,
    )
    rec = await invoker.reconcile(
        "git.commit@1",
        config={},
        input_data={"repo_path": str(repo), "message": "init", "intent_id": "intent-init-1"},
        call=call,
        owner_id="alice",
        host_ports=hp,
    )
    assert rec.outcome is ReconcileOutcome.SUCCEEDED
    assert rec.output["commit_sha"] == commit_out.output["commit_sha"]
    missing = await invoker.reconcile(
        "git.commit@1",
        config={},
        input_data={"repo_path": str(repo), "message": "init", "intent_id": "intent-init"},
        call=call,
        owner_id="alice",
        host_ports=hp,
    )
    assert missing.outcome is ReconcileOutcome.STILL_UNKNOWN

    echo_script = tmp_path / "fake_cli.py"
    echo_script.write_text(
        "#!/usr/bin/env python3\n"
        "import sys, json\n"
        "print(json.dumps({'prompt': sys.stdin.read(), 'argv': sys.argv[1:]}))\n"
    )
    echo_script.chmod(0o755)
    for op_key in ("codex.run@1", "claude.run@1"):
        with pytest.raises(MediationContainmentError):
            await invoker.invoke(
                op_key,
                config={"executable": str(echo_script), "use_workspace": False},
                input_data={"prompt": "--dangerous-flag"},
                call=call,
                owner_id="alice",
                placement=ExecutionPlacement.TRUSTED,
                host_ports=hp,
            )
        with pytest.raises(OperationValidationError, match="workspace"):
            await invoker.invoke(
                op_key,
                config={"executable": str(echo_script)},
                input_data={"prompt": "--dangerous-flag"},
                call=call,
                owner_id="alice",
                placement=ExecutionPlacement.SANDBOXED,
                host_ports={"lumora.host.subprocess@1": runner},
            )
        out = await invoker.invoke(
            op_key,
            config={
                "executable": str(echo_script),
                "output_schema": {"type": "object", "required": ["prompt", "argv"]},
            },
            input_data={"prompt": "--dangerous-flag"},
            call=call,
            owner_id="alice",
            placement=ExecutionPlacement.SANDBOXED,
            host_ports=hp,
        )
        assert out.output["prompt"] == "--dangerous-flag"
        assert "--dangerous-flag" not in out.output["argv"]


@pytest.mark.asyncio
async def test_artifacts_human_review_and_sandboxed_verification(tmp_path: Path):
    catalog = build_v4_catalog()
    invoker = OperationInvoker(catalog, InMemoryResourceStore())
    runner = LocalSubprocessRunner(workspace_root=tmp_path)
    ws = LocalWorkspaceFiles(tmp_path, "root-ver")
    hp = {
        "lumora.host.subprocess@1": runner,
        "lumora.host.workspace@1": ws,
        "human_review.decision_store@1": ReviewDecisionLedger(),
    }
    call = CallInfo(root_execution_id="root-ver", execution_id="e-ver", call_key="k-ver")

    raw_b64 = base64.b64encode(b"release-notes-v4").decode("ascii")
    art = await invoker.invoke(
        "artifacts.store@1",
        config={"namespace": "adlc"},
        input_data={"name": "notes.txt", "content_base64": raw_b64},
        call=call,
        owner_id="alice",
        host_ports=hp,
    )
    read_art = await invoker.invoke(
        "artifacts.read@1",
        config={"namespace": "adlc"},
        input_data={
            "workspace_path": art.output["staged_path"],
            "expected_sha256": art.output["sha256"],
        },
        call=call,
        owner_id="alice",
        host_ports=hp,
    )
    assert read_art.output["sha256"] == art.output["sha256"]

    async def _approve(req: ApprovalRequest) -> ApprovalDecision:
        return ApprovalDecision(approved=True, actor_id="reviewer-1")

    rev = await invoker.invoke(
        "human_review.request@1",
        config={"policy_name": "release"},
        input_data={"subject_kind": "commit", "subject": {"sha": "abc123"}, "prompt": "Approve?"},
        call=call,
        owner_id="alice",
        host_ports=hp,
        context=LocalOperationContext(call, approval_handler=_approve),
    )
    mutated = await invoker.invoke(
        "human_review.confirm_subject@1",
        config={"policy_name": "release"},
        input_data={
            "subject": {"sha": "mutated"},
            "approved_subject_digest": rev.output["subject_digest"],
            "receipt": rev.output["receipt"],
        },
        call=call,
        owner_id="alice",
        host_ports=hp,
    )
    assert mutated.output["matched"] is False

    await ws.write_bytes("candidate.txt", b"verified-bytes")
    with pytest.raises(MediationContainmentError):
        await invoker.invoke(
            "verification.run_check@1",
            config={"check_name": "unit", "command": ["python3", "-c", "print('ok')"]},
            input_data={"candidate_kind": "file", "candidate_path": "candidate.txt"},
            call=call,
            owner_id="alice",
            placement=ExecutionPlacement.TRUSTED,
            host_ports=hp,
        )
    ver_out = await invoker.invoke(
        "verification.run_check@1",
        config={"check_name": "unit", "command": ["python3", "-c", "print('ok')"]},
        input_data={"candidate_kind": "file", "candidate_path": "candidate.txt"},
        call=call,
        owner_id="alice",
        placement=ExecutionPlacement.SANDBOXED,
        host_ports=hp,
    )
    assert ver_out.output["passed"] is True and len(ver_out.output["candidate_digest"]) == 64


@pytest.mark.asyncio
async def test_agents_forwards_tools_and_blocks_ssh_tool_on_deep_agent():
    seen_tools: list[tuple[ToolDefinition, ...]] = []
    seen_histories: list[tuple[ChatMessage, ...]] = []

    class _StubCfg(BaseModel):
        model_config = ConfigDict(extra="forbid")

    @resource_type("test.fake_chat@1", provides=ChatModel, config=_StubCfg)
    class FakeChatResource:
        @staticmethod
        async def build(cfg: _StubCfg, deps: Mapping[str, Any]) -> ChatModel:
            turns = {"n": 0}

            class _Chat:
                async def complete(
                    self,
                    messages: tuple[ChatMessage, ...],
                    *,
                    tools: tuple[ToolDefinition, ...] = (),
                    temperature: float | None = None,
                    max_tokens: int | None = None,
                ) -> ChatResponse:
                    seen_tools.append(tools)
                    seen_histories.append(messages)
                    turns["n"] += 1
                    if turns["n"] == 1:
                        return ChatResponse(
                            content="calling tool",
                            tool_calls=(
                                ChatToolCall(id="c1", name="deploy", arguments={"env": "prod"}),
                            ),
                            model="fake-1",
                        )
                    return ChatResponse(content="done", model="fake-1")

            return _Chat()

    @resource_type("test.fake_tools@1", provides=ToolSource, config=_StubCfg)
    class FakeToolsResource:
        @staticmethod
        async def build(cfg: _StubCfg, deps: Mapping[str, Any]) -> ToolSource:
            class _Tools:
                async def list_tools(self) -> tuple[ToolDefinition, ...]:
                    return (ToolDefinition(name="deploy", effects=Effects.UNSAFE),)

                async def call_tool(
                    self, name: str, arguments: Mapping[str, JsonValue]
                ) -> ToolCallResult:
                    return ToolCallResult(output={"deployed": True})

            return _Tools()

    catalog = build_v4_catalog()
    catalog.register_plugin(
        Plugin(
            key="test_agent_stubs", version="1.0.0", resources=(FakeChatResource, FakeToolsResource)
        )
    )
    catalog.validate()
    cipher = FernetSecretCipher()
    store = InMemoryResourceStore()
    lib = ResourceLibraryService(catalog, store, cipher=cipher)
    chat_res = await lib.create("alice", type_key="test.fake_chat@1", name="chat", config={})
    tools_res = await lib.create("alice", type_key="test.fake_tools@1", name="tools", config={})
    ssh_res = await lib.create(
        "alice",
        type_key="ssh.exec@1",
        name="prod-ssh",
        config={"host": "example.com", "username": "ops", "allowed_commands": ["uptime"]},
    )

    invoker = OperationInvoker(
        catalog, store, dag_builder=ResourceDagBuilder(catalog, store, cipher=cipher)
    )
    call = CallInfo(root_execution_id="ra", execution_id="ea", call_key="ka")

    async def _approve(req: ApprovalRequest) -> ApprovalDecision:
        return ApprovalDecision(approved=True, actor_id="alice")

    out = await invoker.invoke(
        "agents.run@1",
        config={
            "model": str(chat_res.resource_id),
            "tools": [{"source": str(tools_res.resource_id), "pinned_tools": ["deploy"]}],
        },
        input_data={"prompt": "deploy now"},
        call=call,
        owner_id="alice",
        context=LocalOperationContext(call, approval_handler=_approve),
    )
    assert out.output["content"] == "done"
    assert [t.name for t in seen_tools[0]] == ["deploy"]
    assert any(m.tool_calls for m in seen_histories[1])

    assert catalog.operation("agents.deep@1").mediation is Mediation.NONE
    with pytest.raises(OperationValidationError, match="ssh_transport"):
        await invoker.invoke(
            "agents.deep@1",
            config={
                "model": str(chat_res.resource_id),
                "tools": [{"source": str(ssh_res.resource_id)}],
                "use_workspace": False,
            },
            input_data={"prompt": "escape"},
            call=call,
            owner_id="alice",
            placement=ExecutionPlacement.SANDBOXED,
            host_ports={
                "lumora.host.subprocess@1": LocalSubprocessRunner(),
                "lumora.host.ssh_transport@1": object(),
            },
        )
