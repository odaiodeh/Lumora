"""Tests for OperationInvoker, LIFO DI teardown, ShapeRule, MediationGate, Taint, and Tools."""

import asyncio
import hashlib
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Protocol
from uuid import uuid4

import pytest
from pydantic import BaseModel, ConfigDict, JsonValue, SecretStr

from lumora.catalog import Catalog, ShapeRuleError
from lumora.operations import (
    ExecutionPlacement,
    LocalBudgetPort,
    LocalOperationContext,
    MediationContainmentError,
    MediationGate,
    OperationContractMismatchError,
    OperationInvoker,
    OperationValidationError,
    ToolSelectionResolver,
)
from lumora.operations.host import LocalSubprocessRunner, LocalWorkspaceFiles
from lumora.resources.adapters.secret_cipher import FernetSecretCipher
from lumora.resources.builder import ResourceDagBuilder
from lumora.resources.library import ResourceLibraryService
from lumora.resources.store import InMemoryResourceStore
from lumora.sdk import (
    ApprovalDecision,
    ApprovalPolicy,
    ApprovalRequest,
    CallInfo,
    ConditionOp,
    ConfigCondition,
    Contract,
    Effects,
    Mediation,
    OperationContext,
    Plugin,
    Ref,
    ShapeRule,
    SshTransport,
    StreamDelivery,
    ToolCallResult,
    ToolDefinition,
    ToolSelection,
    ToolSource,
    WorkspaceFiles,
    contract,
    operation_type,
    port,
    resource_type,
)

pytestmark = pytest.mark.unit


@port("demo.dep@1")
class DemoDep(Protocol):
    async def read(self) -> str: ...


class DemoDepConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    token: SecretStr
    label: str = "dep"


class DemoInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    text: str


class DemoOutput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    reply: str


@contract("demo.echo@1")
class DemoEchoContract(Contract[DemoInput, DemoOutput]):
    pass


class DemoOpConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    dep: Ref[DemoDep]
    use_workspace: bool = False
    output_schema: dict[str, JsonValue] | None = None
    leak_secret: bool = False


class UnmediatedPrivConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")


def _build_demo_catalog(events: list[str]) -> Catalog:
    @resource_type("demo.dep_res@1", provides=DemoDep, config=DemoDepConfig)
    class DemoDepResource:
        @staticmethod
        async def build(cfg: DemoDepConfig, deps: Mapping[str, Any]):
            token_val = cfg.token.get_secret_value()
            events.append(f"open:{cfg.label}")
            if cfg.label == "fail_build":
                raise RuntimeError(f"build exploded with {token_val}")

            class _Impl:
                async def read(self) -> str:
                    return token_val

                async def aclose(self) -> None:
                    events.append(f"close:{cfg.label}")

            return _Impl()

    @operation_type(
        "demo.echo_op@1",
        implements=DemoEchoContract,
        config=DemoOpConfig,
        effects=Effects.PURE,
        mediation=Mediation.FULL,
        shape_rules=(
            ShapeRule(
                when=(ConfigCondition(path="use_workspace", op=ConditionOp.TRUTHY),),
                require_host_ports=("lumora.host.workspace@1",),
            ),
            ShapeRule(
                when=(ConfigCondition(path="output_schema", op=ConditionOp.EXISTS),),
                output_schema_field="output_schema",
            ),
        ),
    )
    class DemoEchoOp:
        @staticmethod
        async def execute(
            input_data: DemoInput,
            cfg: DemoOpConfig,
            deps: Mapping[str, Any],
            ctx: OperationContext,
            *,
            workspace: WorkspaceFiles | None = None,
        ) -> DemoOutput | dict[str, JsonValue]:
            secret = await deps["dep"].read()
            ctx.trace.annotate("secret_note", f"saw {secret}")
            await ctx.events.emit(
                {"note": f"using {secret}"},
                delivery=StreamDelivery.DURABLE,
                event_type=f"trace:{secret}",
            )
            if input_data.text == "cancel-me":
                raise asyncio.CancelledError("cancelled mid-op")
            if input_data.text == "explode":
                raise RuntimeError(f"failed with {secret}")
            if cfg.output_schema is not None:
                return {"score": 42}
            suffix = ""
            if workspace is not None:
                await workspace.write_bytes("note.txt", b"hello")
                suffix = f":{(await workspace.read_bytes('note.txt')).decode()}"
            reply = (
                f"{input_data.text}:{secret}{suffix}"
                if cfg.leak_secret
                else f"{input_data.text}{suffix}"
            )
            return DemoOutput(reply=reply)

    catalog = Catalog()
    catalog.register_plugin(
        Plugin(
            key="demo",
            version="1.0.0",
            ports=(DemoDep,),
            contracts=(DemoEchoContract,),
            resources=(DemoDepResource,),
            operations=(DemoEchoOp,),
        )
    )
    catalog.validate()
    return catalog


@pytest.mark.asyncio
async def test_invoker_lifo_teardown_and_full_taint_redaction(tmp_path: Path):
    events: list[str] = []
    catalog = _build_demo_catalog(events)
    cipher = FernetSecretCipher()
    store = InMemoryResourceStore()
    lib = ResourceLibraryService(catalog, store, cipher=cipher)
    saved = await lib.create(
        "alice",
        type_key="demo.dep_res@1",
        name="my-dep",
        config={"token": "k9", "label": "d1"},  # Short secret also redacted!
    )
    invoker = OperationInvoker(
        catalog, store, dag_builder=ResourceDagBuilder(catalog, store, cipher=cipher)
    )
    call = CallInfo(root_execution_id="root-1", execution_id="exec-1", call_key="step1")
    ctx = LocalOperationContext(call)
    ws = LocalWorkspaceFiles(tmp_path, "root-1")

    res = await invoker.invoke(
        "demo.echo_op@1",
        config={"dep": str(saved.resource_id), "use_workspace": True, "leak_secret": True},
        input_data={"text": "hi"},
        call=call,
        owner_id="alice",
        host_ports={"lumora.host.workspace@1": ws},
        context=ctx,
    )
    assert res.output == {"reply": "hi:[REDACTED]:hello"}
    assert "k9" not in str(res.events)
    assert "k9" not in str(ctx.trace.annotations)
    assert events == ["open:d1", "close:d1"]

    # Partial DAG build failure still scrubs already-unsealed secret
    bad_res = await lib.create(
        "alice",
        type_key="demo.dep_res@1",
        name="bad-dep",
        config={"token": "canary-build-secret", "label": "fail_build"},
    )
    with pytest.raises(Exception) as exc_info:
        await invoker.invoke(
            "demo.echo_op@1",
            config={"dep": str(bad_res.resource_id)},
            input_data={"text": "hi"},
            call=call,
            owner_id="alice",
        )
    assert "canary-build-secret" not in str(exc_info.value)


@pytest.mark.asyncio
async def test_invoker_owner_isolation_schema_ref_block_and_cancel():
    events: list[str] = []
    catalog = _build_demo_catalog(events)
    store = InMemoryResourceStore()
    lib = ResourceLibraryService(catalog, store, cipher=FernetSecretCipher())
    saved = await lib.create(
        "alice", type_key="demo.dep_res@1", name="alice-dep", config={"token": "tok-1"}
    )
    invoker = OperationInvoker(
        catalog, store, dag_builder=ResourceDagBuilder(catalog, store, cipher=FernetSecretCipher())
    )
    call = CallInfo(root_execution_id="r", execution_id="e", call_key="k")

    with pytest.raises(OperationValidationError, match="owner_id"):
        await invoker.invoke(
            "demo.echo_op@1",
            config={"dep": str(saved.resource_id)},
            input_data={"text": "hi"},
            call=call,
            owner_id="",
        )

    # Cross-owner resource access fails closed
    with pytest.raises(OperationValidationError, match="not accessible"):
        await invoker.invoke(
            "demo.echo_op@1",
            config={"dep": str(saved.resource_id)},
            input_data={"text": "hi"},
            call=call,
            owner_id="bob",
        )

    # External $ref schema rejected without network I/O
    with pytest.raises(ShapeRuleError, match="external"):
        catalog.evaluate_shape(
            "demo.echo_op@1",
            {"dep": str(saved.resource_id), "output_schema": {"$ref": "https://evil.test/s.json"}},
        )

    # Output schema mismatch raises OperationContractMismatchError
    cipher = FernetSecretCipher()
    store2 = InMemoryResourceStore()
    lib2 = ResourceLibraryService(catalog, store2, cipher=cipher)
    saved2 = await lib2.create(
        "alice", type_key="demo.dep_res@1", name="d2", config={"token": "tok-2"}
    )
    invoker2 = OperationInvoker(
        catalog, store2, dag_builder=ResourceDagBuilder(catalog, store2, cipher=cipher)
    )
    with pytest.raises(OperationContractMismatchError):
        await invoker2.invoke(
            "demo.echo_op@1",
            config={
                "dep": str(saved2.resource_id),
                "output_schema": {
                    "type": "object",
                    "properties": {"missing": {"type": "string"}},
                    "required": ["missing"],
                },
            },
            input_data={"text": "ok"},
            call=call,
            owner_id="alice",
        )

    # Cancellation closes LIFO and propagates CancelledError
    events.clear()
    with pytest.raises(asyncio.CancelledError):
        await invoker2.invoke(
            "demo.echo_op@1",
            config={"dep": str(saved2.resource_id)},
            input_data={"text": "cancel-me"},
            call=call,
            owner_id="alice",
        )
    assert events == ["open:dep", "close:dep"]


def test_mediation_gate_and_strict_integer_budget_port():
    @operation_type(
        "demo.unmediated_priv@1",
        implements=DemoEchoContract,
        config=UnmediatedPrivConfig,
        effects=Effects.UNSAFE,
        mediation=Mediation.NONE,
        host_ports=(SshTransport,),
    )
    class UnmediatedPrivOp:
        @staticmethod
        async def execute(input_data: DemoInput, cfg: UnmediatedPrivConfig, deps: Any, ctx: Any):
            return DemoOutput(reply=input_data.text)

    catalog = Catalog()
    catalog.register_plugin(
        Plugin(
            key="demo_priv",
            version="1.0.0",
            contracts=(DemoEchoContract,),
            operations=(UnmediatedPrivOp,),
        )
    )
    desc = catalog.operation("demo.unmediated_priv@1")
    shape = catalog.evaluate_shape("demo.unmediated_priv@1", {})
    gate = MediationGate()

    with pytest.raises(MediationContainmentError, match="SANDBOXED"):
        gate.check(desc, shape, placement=ExecutionPlacement.TRUSTED)
    with pytest.raises(MediationContainmentError, match="privileged host port"):
        gate.check(desc, shape, placement=ExecutionPlacement.SANDBOXED)
    filtered = gate.filter_host_ports(
        desc, {"lumora.host.ssh_transport@1": object(), "lumora.host.workspace@1": object()}
    )
    assert "lumora.host.ssh_transport@1" not in filtered
    assert "lumora.host.workspace@1" in filtered

    # B-01 exact integer micro-USD rejects floats
    with pytest.raises(ValueError, match="exact non-negative integer"):
        LocalBudgetPort(limit_microusd=1.5)  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_tool_selection_distinct_approval_keys_and_post_await_cancel():
    class _FakeToolSource:
        def __init__(self) -> None:
            self.called = 0

        async def list_tools(self) -> tuple[ToolDefinition, ...]:
            return (ToolDefinition(name="delete_db", effects=Effects.UNSAFE),)

        async def call_tool(self, name: str, arguments: Mapping[str, JsonValue]) -> ToolCallResult:
            self.called += 1
            return ToolCallResult(output={"called": name})

    src_id = uuid4()
    src = _FakeToolSource()
    sel = ToolSelection(source=Ref[ToolSource](src_id), pinned_tools=("delete_db",))
    resolved = await ToolSelectionResolver.resolve((sel,), {src_id: src})

    keys: list[str] = []
    call = CallInfo(root_execution_id="r", execution_id="e", call_key="c")

    async def _approve_and_record(req: ApprovalRequest) -> ApprovalDecision:
        keys.append(req.idempotency_key or "")
        return ApprovalDecision(approved=True)

    ctx_ok = LocalOperationContext(call, approval_handler=_approve_and_record)
    await ToolSelectionResolver.invoke_mediated(
        resolved["delete_db"],
        {"table": "a"},
        ctx=ctx_ok,
        call_id="tc-1",
        approval_policy=ApprovalPolicy.ON_UNSAFE,
    )
    await ToolSelectionResolver.invoke_mediated(
        resolved["delete_db"],
        {"table": "b"},
        ctx=ctx_ok,
        call_id="tc-2",
        approval_policy=ApprovalPolicy.ON_UNSAFE,
    )
    assert len(set(keys)) == 2
    assert str(src_id) in keys[0]

    async def _cancel_self(req: ApprovalRequest) -> ApprovalDecision:
        ctx_cancel.cancel.trigger()
        return ApprovalDecision(approved=True)

    ctx_cancel = LocalOperationContext(call, approval_handler=_cancel_self)
    before = src.called
    with pytest.raises(asyncio.CancelledError):
        await ToolSelectionResolver.invoke_mediated(
            resolved["delete_db"],
            {"table": "c"},
            ctx=ctx_cancel,
            call_id="tc-3",
            approval_policy=ApprovalPolicy.ON_UNSAFE,
        )
    assert src.called == before


@pytest.mark.asyncio
async def test_local_subprocess_group_kill_and_workspace_symlink_containment(tmp_path: Path):
    runner = LocalSubprocessRunner(workspace_root=tmp_path, max_output_bytes=64)
    big = await runner.run(("python3", "-c", "print('A' * 10000)"))
    assert big.exit_code == 0
    assert len(big.stdout) == 64

    timed = await runner.run(("python3", "-c", "import time; time.sleep(5)"), timeout_seconds=0.1)
    assert timed.timed_out

    ws = LocalWorkspaceFiles(tmp_path, "exec-root-abc")
    await ws.write_bytes("dir/a.txt", b"content-a")
    assert await ws.read_bytes("dir/a.txt") == b"content-a"
    assert await ws.list_files(".") == ("dir/a.txt",)

    # Symlinked execution root is rejected by O_NOFOLLOW during list_files
    ws_sym = LocalWorkspaceFiles(tmp_path, "exec-sym")
    outside = tmp_path / "outside_dir"
    outside.mkdir()
    (outside / "secret.txt").write_text("nope", encoding="utf-8")
    (tmp_path / hashlib.sha256(b"exec-sym").hexdigest()).symlink_to(outside)
    with pytest.raises(OSError):
        await ws_sym.list_files(".")
