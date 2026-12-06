"""Tests for @port, @host_port, @contract, Ref[P], Slot[C], roles, and sdk.testing doubles."""

import asyncio
from typing import Annotated, Protocol, Union
from uuid import uuid4

import pytest
from pydantic import BaseModel, ConfigDict, ValidationError

from lumora.sdk import (
    ApprovalDecision,
    ApprovalPolicy,
    ApprovalRequest,
    BearerAuth,
    BudgetReport,
    CallBinding,
    ConditionOp,
    ConfigCondition,
    Contract,
    ContractAdapter,
    Effects,
    HostLifetime,
    HttpAuth,
    HttpClientPool,
    Mediation,
    OperationBinding,
    OperationContext,
    Plugin,
    ProgramBinding,
    ProgramRuntime,
    ProgramSlot,
    Ref,
    RetryPolicy,
    Scope,
    ShapeRule,
    Slot,
    SlotRequires,
    StreamDelivery,
    StreamEvent,
    ToolCallResult,
    ToolDefinition,
    ToolSelection,
    ToolSource,
    TrustTier,
    contract,
    contract_refines,
    coordinator_type,
    get_contract_metadata,
    get_host_port_metadata,
    get_operation_spec,
    get_port_metadata,
    get_reconcile_handler,
    get_resource_spec,
    host_port,
    operation_type,
    port,
    port_satisfies,
    resource_type,
)
from lumora.sdk.testing import (
    FakeApprovalPort,
    FakeBearerAuth,
    FakeBudgetPort,
    FakeCancelPort,
    FakeHttpAuth,
    FakeOperationContext,
    FakeProgramRuntime,
    FakeSecretPort,
    FakeToolSource,
)


class TextInput(BaseModel):
    prompt: str


class TextOutput(BaseModel):
    text: str


class DetailedTextOutput(TextOutput):
    tokens: int = 0


class DeltaToken(StreamEvent):
    delivery = StreamDelivery.DELTA
    chunk: str


class ProgressUpdate(StreamEvent):
    delivery = StreamDelivery.LATEST
    percent: int


@port("test.base_llm@1", group="llm")
class BaseLlmPort(Protocol):
    async def complete(self, prompt: str) -> str: ...


@port("test.chat_llm@1", group="llm", extends=BaseLlmPort)
class ChatLlmPort(BaseLlmPort, Protocol):
    async def chat(self, messages: list[str]) -> str: ...


@port("test.storage@1", group="storage")
class StoragePort(Protocol):
    async def read(self, key: str) -> bytes: ...


@host_port("test.host.workspace@1", lifetime=HostLifetime.ATTEMPT)
class WorkspaceHostPort(Protocol):
    async def read_text(self, rel_path: str) -> str: ...


@contract("test.generate@1", family="generation")
class GenerateContract(Contract[TextInput, TextOutput]):
    pass


@contract(
    "test.generate_stream@1",
    family="generation",
    refines=GenerateContract,
)
class StreamingGenerateContract(
    Contract[TextInput, DetailedTextOutput, DeltaToken | ProgressUpdate]
):
    pass


def test_ports_and_host_ports_validation():
    assert get_port_metadata(BaseLlmPort).key == "test.base_llm@1"
    assert get_port_metadata(ChatLlmPort).extends == ("test.base_llm@1",)
    assert port_satisfies(ChatLlmPort, BaseLlmPort)
    assert port_satisfies(BearerAuth, HttpAuth)
    assert not port_satisfies(BaseLlmPort, ChatLlmPort)
    assert get_host_port_metadata(WorkspaceHostPort).lifetime is HostLifetime.ATTEMPT

    with pytest.raises(TypeError, match="Protocol"):

        @port("test.not_proto@1")
        class NotAProtocol:
            pass

    with pytest.raises(ValueError, match="Invalid port key"):

        @port("bad-key")
        class BadKeyPort(Protocol):
            pass

    with pytest.raises(TypeError, match="cannot be both"):
        host_port("test.dual@1")(BaseLlmPort)


def test_contracts_refines_streams_and_adapters():
    base_meta = get_contract_metadata(GenerateContract)
    assert base_meta.key == "test.generate@1"
    assert base_meta.event_schema is None
    assert base_meta.stream_delivery == {}

    stream_meta = get_contract_metadata(StreamingGenerateContract)
    assert stream_meta.refines == "test.generate@1"
    assert stream_meta.event_schema is not None
    assert stream_meta.stream_delivery == {
        "DeltaToken": StreamDelivery.DELTA,
        "ProgressUpdate": StreamDelivery.LATEST,
    }
    assert contract_refines(StreamingGenerateContract, GenerateContract)
    assert not contract_refines(GenerateContract, StreamingGenerateContract)

    with pytest.raises(ValueError, match="without a stream event type"):

        @contract("test.bad_stream@1", stream_delivery=StreamDelivery.DELTA)
        class BadStreamContract(Contract[TextInput, TextOutput]):
            pass

    with pytest.raises(ValueError, match="distinct contracts"):
        ContractAdapter(
            key="test.self_adapter@1",
            source_contract="test.generate@1",
            target_contract="test.generate@1",
        )


def test_ref_monomorphic_uuid_scope_and_subtyping():
    uid = uuid4()
    chat_ref = Ref[ChatLlmPort](uid)
    assert chat_ref.resource_id == uid
    assert chat_ref.port_key == "test.chat_llm@1"
    assert str(chat_ref) == str(uid)

    with pytest.raises(AttributeError):
        chat_ref.resource_id = uuid4()  # type: ignore[misc]

    with pytest.raises(TypeError, match="Union"):
        _ = Ref[BaseLlmPort | StoragePort]

    with pytest.raises(TypeError, match="Union"):
        _ = Ref[Union[BaseLlmPort, StoragePort]]  # noqa: UP007

    with pytest.raises(TypeError, match="@port"):
        _ = Ref[int]

    class ModelWithRefs(BaseModel):
        llm: Ref[BaseLlmPort]
        isolated_auth: Annotated[Ref[HttpAuth], Scope.EDGE_ISOLATED]

    parsed = ModelWithRefs.model_validate({"llm": str(uid), "isolated_auth": str(uid)})
    assert parsed.llm.resource_id == uid
    assert parsed.model_dump(mode="json") == {"llm": str(uid), "isolated_auth": str(uid)}

    # Nominal port subtype accepted in Python.
    subtyped = ModelWithRefs(llm=Ref[ChatLlmPort](uid), isolated_auth=Ref[BearerAuth](uid))
    assert subtyped.llm.resource_id == uid

    # Incompatible port ref rejected.
    with pytest.raises(ValidationError, match="Incompatible Ref port"):
        ModelWithRefs(llm=Ref[StoragePort](uid), isolated_auth=Ref[BearerAuth](uid))

    # Legacy $ref: string rejected.
    with pytest.raises(ValidationError, match=r"\$ref:"):
        ModelWithRefs.model_validate({"llm": "$ref:llm:abc", "isolated_auth": str(uid)})


def test_slots_program_slots_and_call_bindings():
    op_binding = OperationBinding(
        operation_key="test.gen_op@1",
        retry_policy=RetryPolicy(max_attempts=2),
        approval_policy=ApprovalPolicy.ON_UNSAFE,
    )
    pinned_prog = ProgramBinding(program_id=uuid4(), revision=3)
    inline_prog = ProgramBinding(
        inline_coordinator_key="lumora.graph@1",
        inline_config={"steps": []},
        environment_imports={"workspace": "parent_ws"},
    )
    assert not hasattr(pinned_prog, "retry_policy")
    assert not hasattr(inline_prog, "retry_policy")

    with pytest.raises(ValidationError, match="Extra inputs are not permitted"):
        ProgramBinding(program_id=uuid4(), revision=1, retry_policy={})  # type: ignore[call-arg]

    with pytest.raises(ValidationError, match="not both"):
        ProgramBinding(
            program_id=uuid4(),
            revision=1,
            inline_coordinator_key="lumora.graph@1",
            inline_config={},
        )

    class CoordConfig(BaseModel):
        worker: Annotated[
            Slot[GenerateContract],
            SlotRequires(effects_in=(Effects.PURE, Effects.IDEMPOTENT)),
        ]
        reviewer: ProgramSlot[GenerateContract]

    cfg = CoordConfig(
        worker=Slot[GenerateContract](op_binding),
        reviewer=ProgramSlot[GenerateContract](pinned_prog),
    )
    assert isinstance(cfg.worker.binding, OperationBinding)
    assert isinstance(cfg.reviewer.binding, ProgramBinding)

    # ProgramSlot rejects OperationBinding.
    with pytest.raises(ValidationError):
        CoordConfig.model_validate(
            {
                "worker": op_binding.model_dump(mode="json"),
                "reviewer": op_binding.model_dump(mode="json"),
            }
        )

    # Union contracts forbidden on Slot/ProgramSlot.
    with pytest.raises(TypeError, match="Union"):
        _ = Slot[GenerateContract | StreamingGenerateContract]


def test_role_decorators_fail_closed_and_strict_connector_separation():
    class ResourceCfg(BaseModel):
        auth: Ref[BearerAuth]

    @resource_type("test.llm_res@1", provides=ChatLlmPort, config=ResourceCfg)
    class LlmResource:
        async def probe(self, cfg: ResourceCfg) -> None:
            return None

    assert get_resource_spec(LlmResource).supports_probe is True

    class OpCfg(BaseModel):
        llm: Ref[BaseLlmPort]
        tools: list[ToolSelection] = []
        structured: bool = False

    # Fail-closed defaults (K-10): Effects.UNSAFE, Mediation.NONE.
    @operation_type(
        "test.default_op@1",
        implements=(GenerateContract, StreamingGenerateContract),
        config=OpCfg,
        shape_rules=(
            ShapeRule(
                when=(ConfigCondition(path="structured", op=ConditionOp.TRUTHY),),
                contract="test.generate_stream@1",
                require_host_ports=("test.host.workspace@1",),
            ),
        ),
    )
    class DefaultOp:
        pass

    spec = get_operation_spec(DefaultOp)
    assert spec.effects is Effects.UNSAFE
    assert spec.mediation is Mediation.NONE
    with pytest.raises(TypeError, match="Effects.RECONCILABLE"):

        @DefaultOp.reconcile
        async def _bad_reconcile() -> None:
            return None

    @operation_type(
        "test.reconcilable_op@1",
        implements=GenerateContract,
        config=OpCfg,
        effects=Effects.RECONCILABLE,
        mediation=Mediation.FULL,
    )
    class ReconcilableOp:
        pass

    @ReconcilableOp.reconcile
    async def _do_reconcile() -> None:
        return None

    assert get_reconcile_handler(ReconcilableOp) is _do_reconcile

    # K-02 role separation: Operation/Resource cannot hold Slot; Coordinator cannot hold Ref.
    class BadOpCfg(BaseModel):
        child: Slot[GenerateContract]

    with pytest.raises(TypeError, match="cannot contain Slot"):
        operation_type("test.bad_op@1", implements=GenerateContract, config=BadOpCfg)

    with pytest.raises(TypeError, match="cannot contain Slot"):
        resource_type("test.bad_res@1", provides=BaseLlmPort, config=BadOpCfg)

    class BadCoordCfg(BaseModel):
        nested_tools: list[ToolSelection]

    with pytest.raises(TypeError, match="cannot contain live Ref"):
        coordinator_type("test.bad_coord@1", implements=GenerateContract, config=BadCoordCfg)

    # Plugin rejects UNTRUSTED_SANDBOX Python objects.
    with pytest.raises(ValueError, match="TRUSTED_CODE"):
        Plugin(key="bad.tier2", version="1.0.0", trust_tier=TrustTier.UNTRUSTED_SANDBOX)

    # Role decorators reject bare BaseModel (must be a concrete subclass).
    with pytest.raises(TypeError, match="concrete Pydantic BaseModel subclass"):

        @resource_type("test.bare_base_model@1", provides=BaseLlmPort, config=BaseModel)
        class _BareBaseModelRes:
            pass


@pytest.mark.asyncio
async def test_sdk_testing_doubles_satisfy_protocols():
    res_id = uuid4()
    conn_id = uuid4()
    ctx = FakeOperationContext(
        approvals=FakeApprovalPort(
            decisions=[ApprovalDecision(approved=True, reason="ok", actor_id="alice")]
        ),
        secrets=FakeSecretPort(
            secrets={(res_id, "api_key"): "sk-test"},
            bearer_tokens={conn_id: "tok-123"},
        ),
        budget=FakeBudgetPort(initial_microusd=500_000, max_topup_microusd=250_000),
        cancel=FakeCancelPort(),
    )
    assert isinstance(ctx, OperationContext)
    assert await ctx.secrets.get_secret(res_id, "api_key") == "sk-test"
    assert await ctx.secrets.get_bearer_token(conn_id) == "tok-123"
    decision = await ctx.approvals.request(ApprovalRequest(action="git.push", summary="Push PR"))
    assert decision.approved is True
    assert await ctx.budget.request_topup(200_000) is True
    assert await ctx.budget.request_topup(200_000) is False
    await ctx.budget.record_usage(BudgetReport(cost_microusd=100_000, input_tokens=50))
    assert await ctx.budget.remaining_microusd() == 600_000
    await ctx.events.emit(DeltaToken(chunk="hi"), delivery=StreamDelivery.DELTA)
    assert ctx.events.events[0].payload == {"chunk": "hi"}
    async with ctx.trace.span("step", attributes={"k": 1}):
        ctx.trace.annotate("done", True)
    assert ctx.trace.spans == [("step", {"k": 1})]
    ctx.cancel.trigger()
    assert ctx.cancel.is_cancelled() is True
    with pytest.raises(asyncio.CancelledError):
        ctx.cancel.check_cancelled()

    async def handler(binding: CallBinding, payload: dict, options):
        return {"echo": payload["prompt"]}

    rt = FakeProgramRuntime(handler=handler)
    assert isinstance(rt, ProgramRuntime)
    binding = OperationBinding(operation_key="test.default_op@1")
    out = await rt.invoke(Slot[GenerateContract](binding), TextInput(prompt="hello"))
    assert out == {"echo": "hello"}
    blob_ref = await rt.store_blob(b'{"big":true}')
    assert await rt.load_blob(blob_ref) == b'{"big":true}'
    t0 = rt.now_epoch_ms()
    await rt.sleep(1.5)
    assert rt.now_epoch_ms() == t0 + 1500

    tool_src = FakeToolSource(tools=(ToolDefinition(name="search", effects=Effects.PURE),))
    assert isinstance(tool_src, ToolSource)
    assert (await tool_src.list_tools())[0].name == "search"
    res = await tool_src.call_tool("search", {"q": "lumora"})
    assert isinstance(res, ToolCallResult)

    http_auth = FakeHttpAuth({"X-Api-Key": "k"})
    bearer_auth = FakeBearerAuth("tok")
    assert isinstance(http_auth, HttpAuth)
    assert isinstance(bearer_auth, BearerAuth)
    assert await bearer_auth.bearer_token() == "tok"


async def test_approval_policy_single_host_port_and_fake_budget_tokens():
    assert ApprovalPolicy.NONE.requires_approval(Effects.UNSAFE) is False
    assert ApprovalPolicy.REQUIRED.requires_approval(Effects.PURE) is True
    assert ApprovalPolicy.ON_UNSAFE.requires_approval(Effects.PURE) is False
    assert ApprovalPolicy.ON_UNSAFE.requires_approval(Effects.IDEMPOTENT) is True
    assert ApprovalPolicy.ON_UNSAFE.requires_approval(Effects.RECONCILABLE) is True
    assert ApprovalPolicy.ON_UNSAFE.requires_approval(Effects.UNSAFE) is True

    class _SingleHpCfg(BaseModel):
        model_config = ConfigDict(extra="forbid")

    @operation_type(
        "test.single_hp_op@1",
        implements=GenerateContract,
        config=_SingleHpCfg,
        effects=Effects.PURE,
        mediation=Mediation.FULL,
        host_ports=HttpClientPool,
    )
    async def _single_hp_op(inp, cfg, deps, ctx):
        del inp, cfg, deps, ctx
        return {"text": "ok"}

    assert get_operation_spec(_single_hp_op).host_ports == ("lumora.host.http_pool@1",)

    budget = FakeBudgetPort(initial_microusd=100, max_topup_microusd=500, max_topup_tokens=50)
    assert await budget.request_topup(100, additional_tokens=30) is True
    assert budget.token_topups == [30]
    assert await budget.request_topup(10, additional_tokens=25) is False
