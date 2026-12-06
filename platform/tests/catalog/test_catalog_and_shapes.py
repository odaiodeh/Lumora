"""Tests for lumora.catalog: Tier-1/Tier-2 loader, golden schemas, refines, adapters, ShapeRules."""

import hashlib
import hmac
from typing import Annotated, Protocol
from uuid import uuid4

import pytest
from pydantic import BaseModel, ConfigDict, Field

from lumora.catalog import (
    AdapterResolutionError,
    Catalog,
    ContractCompatibilityError,
    DuplicateRegistrationError,
    ShapeRuleError,
    TrustTierViolationError,
    UnknownDescriptorError,
    canonical_manifest_bytes,
    introspect_config_model,
    introspect_config_schema,
    plugin_to_manifest,
)
from lumora.sdk import (
    BearerAuth,
    ConditionOp,
    ConfigCondition,
    Contract,
    ContractAdapter,
    ContractMetadata,
    Effects,
    HostLifetime,
    HttpAuth,
    IsolateHostPorts,
    Mediation,
    Plugin,
    PluginManifest,
    ProgramSlot,
    Ref,
    RequireSandboxedMediation,
    Scope,
    ShapeRule,
    Slot,
    SlotRequires,
    StreamDelivery,
    StreamEvent,
    ToolSelection,
    TrustTier,
    contract,
    coordinator_type,
    host_port,
    operation_type,
    port,
    resource_type,
)


class _HmacVerifier:
    def __init__(self, secret: bytes) -> None:
        self._secret = secret

    def sign(self, manifest: PluginManifest) -> str:
        digest = hmac.new(
            self._secret, canonical_manifest_bytes(manifest), hashlib.sha256
        ).hexdigest()
        return f"hmac-sha256:{digest}"

    def verify(self, canonical_payload: bytes, signature: str) -> bool:
        digest = hmac.new(self._secret, canonical_payload, hashlib.sha256).hexdigest()
        expected = f"hmac-sha256:{digest}"
        return hmac.compare_digest(expected, signature)


class PromptIn(BaseModel):
    prompt: str


class PromptOut(BaseModel):
    answer: str


class StructuredOut(BaseModel):
    answer: str
    confidence: float


class LegacyIn(BaseModel):
    query: str
    mode: str = "fast"


class LegacyOut(BaseModel):
    result: str


class TokenChunk(StreamEvent):
    delivery = StreamDelivery.DELTA
    text: str


@port("cat.llm@1", group="llm")
class CatLlm(Protocol):
    async def generate(self, prompt: str) -> str: ...


@port("cat.chat_llm@1", group="llm", extends=CatLlm)
class CatChatLlm(CatLlm, Protocol):
    async def chat(self, prompt: str) -> str: ...


@host_port("cat.host.workspace@1", lifetime=HostLifetime.ATTEMPT)
class CatWorkspace(Protocol):
    async def read(self, path: str) -> str: ...


@contract("cat.ask@1", family="qa")
class AskContract(Contract[PromptIn, PromptOut]):
    pass


@contract("cat.ask_structured@1", family="qa", refines=AskContract)
class AskStructuredContract(Contract[PromptIn, StructuredOut, TokenChunk]):
    pass


@contract("cat.legacy_query@1", family="search")
class LegacyQueryContract(Contract[LegacyIn, LegacyOut]):
    pass


class BearerResourceCfg(BaseModel):
    label: str = "default"


@resource_type("cat.bearer_res@1", provides=BearerAuth, config=BearerResourceCfg)
class BearerResource:
    async def probe(self) -> None:
        return None


class ChatLlmResourceCfg(BaseModel):
    auth: Ref[HttpAuth]
    isolated_backup_auth: Annotated[Ref[BearerAuth], Scope.EDGE_ISOLATED] | None = None
    model: str = "gpt-test"


@resource_type("cat.chat_llm_res@1", provides=CatChatLlm, config=ChatLlmResourceCfg)
class ChatLlmResource:
    pass


class AskOpCfg(BaseModel):
    llm: Ref[CatLlm]
    tools: list[ToolSelection] = Field(default_factory=list)
    structured_mode: bool = False
    use_workspace: bool = False
    response_schema: dict[str, object] | None = None


@operation_type(
    "cat.ask_op@1",
    implements=(AskContract, AskStructuredContract),
    config=AskOpCfg,
    effects=Effects.PURE,
    mediation=Mediation.FULL,
    shape_rules=(
        ShapeRule(
            when=(ConfigCondition(path="structured_mode", op=ConditionOp.TRUTHY),),
            contract="cat.ask_structured@1",
            output_schema_field="response_schema",
        ),
        ShapeRule(
            when=(ConfigCondition(path="use_workspace", op=ConditionOp.EQUALS, value=True),),
            require_host_ports=("cat.host.workspace@1",),
        ),
    ),
)
class AskOperation:
    pass


class LegacyOpCfg(BaseModel):
    endpoint: str = "https://example.invalid"


@operation_type(
    "cat.legacy_op@1",
    implements=LegacyQueryContract,
    config=LegacyOpCfg,
    effects=Effects.IDEMPOTENT,
    mediation=Mediation.NONE,
)
class LegacyOperation:
    pass


class OrchestratorCfg(BaseModel):
    responder: Annotated[
        Slot[AskContract],
        SlotRequires(effects_in=(Effects.PURE,)),
    ]
    sub_program: ProgramSlot[AskContract]


@coordinator_type("cat.orchestrator@1", implements=AskStructuredContract, config=OrchestratorCfg)
class OrchestratorProgram:
    pass


LEGACY_TO_ASK_ADAPTER = ContractAdapter(
    key="cat.legacy_to_ask@1",
    source_contract="cat.legacy_query@1",
    target_contract="cat.ask@1",
    input_mapping={"query": "$.prompt", "mode": 'const:"accurate"'},
    output_mapping={"answer": "$.result"},
)


def _sample_plugin() -> Plugin:
    return Plugin(
        key="cat.demo",
        version="1.2.3",
        ports=(CatLlm, CatChatLlm),
        host_ports=(CatWorkspace,),
        contracts=(AskContract, AskStructuredContract, LegacyQueryContract),
        adapters=(LEGACY_TO_ASK_ADAPTER,),
        resources=(BearerResource, ChatLlmResource),
        operations=(AskOperation, LegacyOperation),
        coordinators=(OrchestratorProgram,),
        policy_presets=(
            IsolateHostPorts(host_ports=("cat.host.workspace@1",)),
            RequireSandboxedMediation(),
        ),
    )


def test_tier1_catalog_registration_discovery_and_validation():
    catalog = Catalog()
    record = catalog.register_plugin(_sample_plugin())
    catalog.validate()
    assert record.key == "cat.demo"
    assert len(catalog.policy_presets()) == 2

    # Nominal port discovery via extends=.
    http_providers = {r.key for r in catalog.resources_providing("lumora.http_auth@1")}
    assert http_providers == {"cat.bearer_res@1"}
    llm_providers = {r.key for r in catalog.resources_providing("cat.llm@1")}
    assert llm_providers == {"cat.chat_llm_res@1"}

    # Nominal contract refines= discovery + kind filtering + SlotRequires filtering.
    all_ask = {c.key for c in catalog.callables_implementing("cat.ask@1")}
    assert all_ask == {"cat.ask_op@1", "cat.orchestrator@1"}

    programs_only = {c.key for c in catalog.callables_implementing("cat.ask@1", kind="program")}
    assert programs_only == {"cat.orchestrator@1"}

    with_adapted = {
        c.key for c in catalog.callables_implementing("cat.ask@1", include_adapted=True)
    }
    assert with_adapted == {"cat.ask_op@1", "cat.orchestrator@1", "cat.legacy_op@1"}

    streaming_only = {
        c.key
        for c in catalog.callables_implementing(
            "cat.ask@1",
            requires=SlotRequires(stream_deliveries=(StreamDelivery.DELTA,)),
        )
    }
    assert streaming_only == {"cat.ask_op@1", "cat.orchestrator@1"}

    # Duplicate plugin registration fails atomically without corrupting catalog.
    with pytest.raises(DuplicateRegistrationError):
        catalog.register_plugin(_sample_plugin())
    assert catalog.runtime_operation("cat.ask_op@1") is AskOperation


def test_golden_schema_and_tier1_vs_tier2_introspection_parity():
    res_schema, res_refs, res_slots = introspect_config_model(ChatLlmResourceCfg)
    assert res_slots == ()
    assert res_schema["properties"]["auth"] == {
        "title": "Auth",
        "type": "string",
        "format": "uuid",
        "x-lumora-ref": {"port": "lumora.http_auth@1", "scope": "attempt_shared"},
    }
    isolated_prop = res_schema["properties"]["isolated_backup_auth"]
    assert any(
        branch.get("x-lumora-ref") == {"port": "lumora.bearer_auth@1", "scope": "edge_isolated"}
        for branch in isolated_prop["anyOf"]
        if isinstance(branch, dict)
    )
    # Pure JSON Schema introspection matches Python model introspection 1:1.
    schema_refs, schema_slots = introspect_config_schema(res_schema)
    assert schema_slots == ()
    assert {(r.path, r.port_key, r.scope, r.required) for r in schema_refs} == {
        (r.path, r.port_key, r.scope, r.required) for r in res_refs
    }

    coord_schema, coord_refs, coord_slots = introspect_config_model(OrchestratorCfg)
    assert coord_refs == ()
    assert coord_schema["properties"]["responder"]["x-lumora-slot"] == {
        "contract": "cat.ask@1",
        "kind": "any",
        "requires": {
            "effects_in": ["pure"],
            "requires_stream": False,
            "stream_deliveries": [],
            "required_families": [],
            "tags": [],
        },
    }
    assert coord_schema["properties"]["sub_program"]["x-lumora-slot"] == {
        "contract": "cat.ask@1",
        "kind": "program",
    }
    schema_c_refs, schema_c_slots = introspect_config_schema(coord_schema)
    assert schema_c_refs == ()
    assert {(s.path, s.contract_key, s.program_only, s.required) for s in schema_c_slots} == {
        (s.path, s.contract_key, s.program_only, s.required) for s in coord_slots
    }


def test_shape_rule_engine_and_contract_adapter_engine():
    catalog = Catalog()
    catalog.register_plugin(_sample_plugin())
    catalog.validate()

    # Default shape (no rules matched).
    default_shape = catalog.evaluate_shape("cat.ask_op@1", {"llm": str(uuid4())})
    assert default_shape.contract_key == "cat.ask@1"
    assert default_shape.required_host_ports == ()
    assert default_shape.matched_rule_indices == ()

    # Matching both rules + dynamic output schema override.
    custom_schema = {
        "type": "object",
        "properties": {"answer": {"type": "string"}, "score": {"type": "number"}},
        "required": ["answer", "score"],
    }
    shaped = catalog.evaluate_shape(
        "cat.ask_op@1",
        {
            "llm": str(uuid4()),
            "structured_mode": True,
            "use_workspace": True,
            "response_schema": custom_schema,
        },
    )
    assert shaped.contract_key == "cat.ask_structured@1"
    assert shaped.required_host_ports == ("cat.host.workspace@1",)
    assert shaped.output_schema == custom_schema
    assert shaped.matched_rule_indices == (0, 1)

    # Invalid dynamic JSON Schema fails closed with ShapeRuleError.
    with pytest.raises(ShapeRuleError, match="invalid JSON Schema"):
        catalog.evaluate_shape(
            "cat.ask_op@1",
            {
                "llm": str(uuid4()),
                "structured_mode": True,
                "response_schema": {"type": "not-a-valid-json-schema-type"},
            },
        )

    # Pure-data ContractAdapter evaluation.
    adapter = catalog.find_adapter("cat.legacy_query@1", "cat.ask@1")
    assert adapter is not None
    adapted_in = catalog.adapter_engine.adapt_input(adapter, {"prompt": "hello"})
    assert adapted_in == {"query": "hello", "mode": "accurate"}
    adapted_out = catalog.adapter_engine.adapt_output(adapter, {"result": "world"})
    assert adapted_out == {"answer": "world"}

    with pytest.raises(AdapterResolutionError, match="missing key"):
        catalog.adapter_engine.adapt_input(adapter, {})


def test_tier2_signed_manifest_loads_without_python_and_enforces_fail_closed_security():
    verifier = _HmacVerifier(b"top-secret-signing-key")
    base_manifest = plugin_to_manifest(_sample_plugin()).model_copy(
        update={"key": "ext.sandboxed", "trust_tier": TrustTier.UNTRUSTED_SANDBOX}
    )

    # Unsigned manifest rejected fail-closed.
    catalog = Catalog()
    with pytest.raises(TrustTierViolationError, match="missing a signature"):
        catalog.register_manifest(base_manifest.model_dump_json(), verifier=verifier)

    # Tampered signature rejected fail-closed.
    bad_signed = base_manifest.model_copy(update={"signature": "hmac-sha256:deadbeef"})
    with pytest.raises(TrustTierViolationError, match="failed signature"):
        catalog.register_manifest(bad_signed.model_dump_json(), verifier=verifier)

    # Valid signature succeeds with ZERO Python runtime bindings in Control Plane.
    good_signed = base_manifest.model_copy(update={"signature": verifier.sign(base_manifest)})
    record = catalog.register_manifest(good_signed.model_dump_json(), verifier=verifier)
    catalog.validate()
    assert record.trust_tier is TrustTier.UNTRUSTED_SANDBOX

    # ShapeRules evaluate identically on Tier-2 operations!
    tier2_shape = catalog.evaluate_shape("cat.ask_op@1", {"structured_mode": True})
    assert tier2_shape.contract_key == "cat.ask_structured@1"

    # Control Plane MUST NOT access Python runtime bindings for Tier-2 entries (S-02).
    with pytest.raises(TrustTierViolationError):
        catalog.runtime_operation("cat.ask_op@1")
    with pytest.raises(TrustTierViolationError):
        catalog.runtime_resource("cat.chat_llm_res@1")
    with pytest.raises(TrustTierViolationError):
        catalog.runtime_coordinator("cat.orchestrator@1")
    with pytest.raises(TrustTierViolationError):
        catalog.runtime_config_model("operation", "cat.ask_op@1")


def test_catalog_validate_detects_missing_refs_and_cycles():
    verifier = _HmacVerifier(b"k")
    cyclic_manifest = PluginManifest(
        key="ext.cyclic",
        version="1.0.0",
        trust_tier=TrustTier.UNTRUSTED_SANDBOX,
        contracts=(
            get_contract_metadata_dict("cyc.a@1", refines="cyc.b@1"),
            get_contract_metadata_dict("cyc.b@1", refines="cyc.a@1"),
        ),
    )
    signed = cyclic_manifest.model_copy(update={"signature": verifier.sign(cyclic_manifest)})
    catalog = Catalog(include_core_ports=False)
    catalog.register_manifest(signed.model_dump_json(), verifier=verifier)
    with pytest.raises(ContractCompatibilityError, match="Cyclic @contract"):
        catalog.validate()

    dangling_manifest = PluginManifest(
        key="ext.dangling",
        version="1.0.0",
        trust_tier=TrustTier.UNTRUSTED_SANDBOX,
        contracts=(get_contract_metadata_dict("dng.a@1", refines="dng.missing@1"),),
    )
    signed_dng = dangling_manifest.model_copy(
        update={"signature": verifier.sign(dangling_manifest)}
    )
    catalog2 = Catalog(include_core_ports=False)
    catalog2.register_manifest(signed_dng.model_dump_json(), verifier=verifier)
    with pytest.raises(UnknownDescriptorError, match="unknown contract"):
        catalog2.validate()


def get_contract_metadata_dict(key: str, *, refines: str | None = None):
    return ContractMetadata(
        key=key,
        family="test",
        refines=refines,
        input_schema={"type": "object"},
        output_schema={"type": "object"},
    )


def test_plugin_to_manifest_preserves_resource_host_ports():
    from lumora.catalog.introspection import plugin_to_manifest
    from lumora.sdk import ConnectionTokenPort, SshTransport, get_host_port_metadata, port

    @port("cat.hp_port@1")
    class _HpPort(Protocol):
        pass

    class _HpResCfg(BaseModel):
        model_config = ConfigDict(extra="forbid")
        host: str = "example.com"

    @resource_type(
        "cat.hp_res@1",
        provides=_HpPort,
        config=_HpResCfg,
        host_ports=(SshTransport, ConnectionTokenPort),
    )
    class _HpRes:
        @staticmethod
        def build(cfg: _HpResCfg):
            del cfg
            return object()

    manifest = plugin_to_manifest(
        Plugin(key="cat.hp_plugin", version="1.0.0", ports=(_HpPort,), resources=(_HpRes,))
    )
    expected = (
        get_host_port_metadata(SshTransport).key,
        get_host_port_metadata(ConnectionTokenPort).key,
    )
    assert manifest.resources[0].host_ports == expected
