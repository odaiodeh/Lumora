"""Regression tests for all M1 Catalog adversarial review findings."""

import hashlib
import hmac
from dataclasses import dataclass

import pytest
from pydantic import BaseModel, Field

from lumora.catalog import (
    AdapterResolutionError,
    Catalog,
    CatalogError,
    DuplicateRegistrationError,
    TrustTierViolationError,
    UnknownDescriptorError,
    canonical_manifest_bytes,
    evaluate_mapping,
    introspect_config_model,
    introspect_config_schema,
)
from lumora.sdk import (
    ConditionOp,
    ConfigCondition,
    Contract,
    ContractAdapter,
    ContractMetadata,
    Effects,
    HttpAuth,
    ManifestCoordinator,
    ManifestOperation,
    Mediation,
    Plugin,
    PluginManifest,
    PortMetadata,
    Ref,
    ShapeRule,
    SlotRequires,
    TrustTier,
    contract,
    coordinator_type,
    operation_type,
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
        return hmac.compare_digest(f"hmac-sha256:{digest}", signature)


class PingIn(BaseModel):
    msg: str


class PingOut(BaseModel):
    reply: str


@contract("creg.ping@1", family="ping")
class PingContract(Contract[PingIn, PingOut]):
    pass


@contract("creg.pong@1", family="ping")
class PongContract(Contract[PingIn, PingOut]):
    pass


def test_catalog_has_no_public_unsigned_tier2_write_and_isolates_role_bindings():
    assert not hasattr(Catalog, "register_installed")

    class SharedResCfg(BaseModel):
        label: str = "tier1-res"

    @resource_type("creg.shared@1", provides=HttpAuth, config=SharedResCfg)
    class SharedTier1Resource:
        pass

    catalog = Catalog()
    catalog.register_plugin(
        Plugin(
            key="creg.tier1",
            version="1.0.0",
            contracts=(PingContract,),
            resources=(SharedTier1Resource,),
        )
    )

    verifier = _HmacVerifier(b"secret")
    manifest = PluginManifest(
        key="creg.tier2",
        version="1.0.0",
        trust_tier=TrustTier.UNTRUSTED_SANDBOX,
        operations=(
            ManifestOperation(
                key="creg.shared@1",
                implements=("creg.ping@1",),
                config_schema={"type": "object", "properties": {}},
            ),
        ),
    )
    signed = manifest.model_copy(update={"signature": verifier.sign(manifest)})
    catalog.register_manifest(signed.model_dump_json(), verifier=verifier)
    catalog.validate()

    # Tier-1 resource resolves its config model, while Tier-2 operation with same key fails closed.
    assert catalog.runtime_config_model("resource", "creg.shared@1") is SharedResCfg
    with pytest.raises(TrustTierViolationError):
        catalog.runtime_config_model("operation", "creg.shared@1")


def test_catalog_snapshots_prevent_post_verification_mutation():
    class OpCfg(BaseModel):
        flag: bool = False

    @operation_type("creg.imm_op@1", implements=PingContract, config=OpCfg)
    class ImmOp:
        pass

    adapter = ContractAdapter(
        key="creg.adapt@1",
        source_contract="creg.ping@1",
        target_contract="creg.pong@1",
        input_mapping={"msg": "$.msg"},
        output_mapping={"reply": "$.reply"},
    )
    catalog = Catalog()
    record = catalog.register_plugin(
        Plugin(
            key="creg.imm",
            version="1.0.0",
            contracts=(PingContract, PongContract),
            adapters=(adapter,),
            operations=(ImmOp,),
        )
    )
    # Mutate returned registration record and lookup results in place.
    record.adapters[0].input_mapping["msg"] = 'const:"tampered"'
    fetched_adapter = catalog.adapter("creg.adapt@1")
    fetched_adapter.input_mapping["msg"] = 'const:"tampered-again"'
    fetched_contract = catalog.contract("creg.ping@1")
    fetched_contract.metadata.input_schema["tampered"] = True

    # Catalog internal state remains untouched.
    assert catalog.adapter("creg.adapt@1").input_mapping["msg"] == "$.msg"
    assert "tampered" not in catalog.contract("creg.ping@1").metadata.input_schema


def test_catalog_intra_record_duplicate_rolls_back_atomically_and_allows_retry():
    verifier = _HmacVerifier(b"atomic")
    bad_manifest = PluginManifest(
        key="creg.dup_plugin",
        version="1.0.0",
        trust_tier=TrustTier.UNTRUSTED_SANDBOX,
        ports=(
            PortMetadata(key="creg.dup_port@1", group="test"),
            PortMetadata(key="creg.dup_port@1", group="test"),
        ),
    )
    bad_signed = bad_manifest.model_copy(update={"signature": verifier.sign(bad_manifest)})
    catalog = Catalog(include_core_ports=False)
    with pytest.raises(DuplicateRegistrationError):
        catalog.register_manifest(bad_signed.model_dump_json(), verifier=verifier)

    # Neither the plugin nor the first port leaked into catalog state.
    assert catalog.plugins() == ()
    assert catalog.ports() == ()

    # Retrying with the corrected manifest succeeds cleanly.
    fixed_manifest = bad_manifest.model_copy(
        update={"ports": (PortMetadata(key="creg.dup_port@1", group="test"),)}
    )
    fixed_signed = fixed_manifest.model_copy(update={"signature": verifier.sign(fixed_manifest)})
    catalog.register_manifest(fixed_signed.model_dump_json(), verifier=verifier)
    assert len(catalog.plugins()) == 1
    assert len(catalog.ports()) == 1


def test_unified_wire_path_introspection_for_dataclass_alias_prefix_items_and_ref_siblings():
    @dataclass
    class NestedAuth:
        primary: Ref[HttpAuth]

    class ComplexCfg(BaseModel):
        aliased_auth: Ref[HttpAuth] = Field(alias="authRef")
        nested: NestedAuth
        pair: tuple[Ref[HttpAuth], str]

    schema, refs_from_model, slots_from_model = introspect_config_model(ComplexCfg)
    refs_from_schema, slots_from_schema = introspect_config_schema(schema)
    assert slots_from_model == ()
    assert refs_from_model == refs_from_schema
    assert {r.path for r in refs_from_model} == {"authRef", "nested.primary", "pair[0]"}

    # Tier-2 adversarial schema: $ref with sibling forbidden x-lumora-slot on an operation.
    verifier = _HmacVerifier(b"adv")
    sneaky_op_manifest = PluginManifest(
        key="creg.sneaky_op",
        version="1.0.0",
        trust_tier=TrustTier.UNTRUSTED_SANDBOX,
        contracts=(
            ContractMetadata(
                key="creg.c@1",
                input_schema={"type": "object"},
                output_schema={"type": "object"},
            ),
        ),
        operations=(
            ManifestOperation(
                key="creg.sneaky_op@1",
                implements=("creg.c@1",),
                config_schema={
                    "$defs": {"Plain": {"type": "object"}},
                    "type": "object",
                    "properties": {
                        "hidden": {
                            "$ref": "#/$defs/Plain",
                            "x-lumora-slot": {"contract": "creg.c@1", "kind": "any"},
                        }
                    },
                },
            ),
        ),
    )
    signed_sneaky_op = sneaky_op_manifest.model_copy(
        update={"signature": verifier.sign(sneaky_op_manifest)}
    )
    catalog = Catalog()
    with pytest.raises(CatalogError, match="cannot declare x-lumora-slot"):
        catalog.register_manifest(signed_sneaky_op.model_dump_json(), verifier=verifier)

    # Tier-2 adversarial schema: prefixItems hiding x-lumora-ref on a coordinator.
    sneaky_coord_manifest = PluginManifest(
        key="creg.sneaky_coord",
        version="1.0.0",
        trust_tier=TrustTier.UNTRUSTED_SANDBOX,
        contracts=(
            ContractMetadata(
                key="creg.c2@1",
                input_schema={"type": "object"},
                output_schema={"type": "object"},
            ),
        ),
        coordinators=(
            ManifestCoordinator(
                key="creg.sneaky_coord@1",
                implements="creg.c2@1",
                config_schema={
                    "type": "object",
                    "properties": {
                        "tuple_field": {
                            "type": "array",
                            "prefixItems": [
                                {"type": "string", "x-lumora-ref": {"port": "lumora.http_auth@1"}}
                            ],
                        }
                    },
                },
            ),
        ),
    )
    signed_sneaky_coord = sneaky_coord_manifest.model_copy(
        update={"signature": verifier.sign(sneaky_coord_manifest)}
    )
    with pytest.raises(CatalogError, match="cannot declare x-lumora-ref"):
        catalog.register_manifest(signed_sneaky_coord.model_dump_json(), verifier=verifier)

    # Non-local $ref rejected fail-closed.
    with pytest.raises(CatalogError, match="Unsupported non-local"):
        introspect_config_schema({"$ref": "https://evil.example/schema.json"})

    # Connector inside $ref target when outer node ALSO has its own connector is still caught.
    refs_dual, slots_dual = introspect_config_schema(
        {
            "$defs": {
                "HiddenSlot": {
                    "type": "object",
                    "x-lumora-slot": {"contract": "creg.c@1", "kind": "any"},
                }
            },
            "type": "object",
            "properties": {
                "field": {
                    "x-lumora-ref": {"port": "lumora.http_auth@1"},
                    "$ref": "#/$defs/HiddenSlot",
                }
            },
        }
    )
    assert len(refs_dual) == 1 and len(slots_dual) == 1

    # Connector reached through $ref inside `not` is rejected fail-closed.
    with pytest.raises(CatalogError, match="unsupported JSON Schema keyword 'not'"):
        introspect_config_schema(
            {
                "$defs": {"HiddenRef": {"x-lumora-ref": {"port": "lumora.http_auth@1"}}},
                "type": "object",
                "not": {"$ref": "#/$defs/HiddenRef"},
            }
        )

    # Connector inside unevaluatedProperties is discovered (cannot be hidden from role check).
    refs_uneval, _ = introspect_config_schema(
        {
            "type": "object",
            "unevaluatedProperties": {"x-lumora-ref": {"port": "lumora.http_auth@1"}},
        }
    )
    assert len(refs_uneval) == 1

    # Ambiguous dotted alias on connector-bearing property is rejected fail-closed.
    class AmbiguousAliasCfg(BaseModel):
        auth: Ref[HttpAuth] = Field(alias="nested.auth")

    with pytest.raises(CatalogError, match="Ambiguous property name"):
        introspect_config_model(AmbiguousAliasCfg)

    # $dynamicRef inside `not` (including on a `type: null` branch) is rejected fail-closed.
    with pytest.raises(CatalogError, match="Unsupported JSON Schema keyword"):
        introspect_config_schema({"type": "object", "not": {"$dynamicRef": "#meta"}})
    with pytest.raises(CatalogError, match="Unsupported JSON Schema keyword"):
        introspect_config_schema(
            {
                "type": "object",
                "anyOf": [{"type": "null", "$dynamicRef": "#meta"}, {"type": "string"}],
            }
        )

    # Benign property named `x-lumora-ref` inside `not` or literal default data is allowed.
    benign_refs, benign_slots = introspect_config_schema(
        {
            "type": "object",
            "not": {"type": "object", "properties": {"x-lumora-ref": {"type": "string"}}},
            "properties": {
                "dotted.note": {
                    "type": "object",
                    "default": {"x-lumora-ref": {"port": "lumora.http_auth@1"}},
                }
            },
        }
    )
    assert benign_refs == ()
    assert benign_slots == ()


def test_evaluate_mapping_rejects_overlapping_destinations_directly():
    with pytest.raises(AdapterResolutionError, match="Overlapping mapping destination"):
        evaluate_mapping({"a": "$.obj", "a.b": "$.val"}, {"obj": {"x": 1}, "val": 2})


def test_catalog_validate_two_hop_missing_ancestor_raises_unknown_descriptor_not_keyerror():
    verifier = _HmacVerifier(b"twohop")
    manifest = PluginManifest(
        key="creg.twohop",
        version="1.0.0",
        trust_tier=TrustTier.UNTRUSTED_SANDBOX,
        contracts=(
            ContractMetadata(
                key="creg.leaf@1",
                refines="creg.mid@1",
                input_schema={"type": "object"},
                output_schema={"type": "object"},
            ),
            ContractMetadata(
                key="creg.mid@1",
                refines="creg.missing_root@1",
                input_schema={"type": "object"},
                output_schema={"type": "object"},
            ),
        ),
    )
    signed = manifest.model_copy(update={"signature": verifier.sign(manifest)})
    catalog = Catalog(include_core_ports=False)
    catalog.register_manifest(signed.model_dump_json(), verifier=verifier)
    with pytest.raises(UnknownDescriptorError, match="creg.missing_root@1"):
        catalog.validate()


def test_slot_requires_enforces_tags_and_excludes_programs_on_effects_or_mediation():
    class EmptyCfg(BaseModel):
        pass

    @operation_type(
        "creg.tagged_op@1",
        implements=PingContract,
        config=EmptyCfg,
        effects=Effects.PURE,
        mediation=Mediation.FULL,
        tags=("fast", "safe"),
    )
    class TaggedOp:
        pass

    @coordinator_type(
        "creg.tagged_prog@1",
        implements=PingContract,
        config=EmptyCfg,
        tags=("fast",),
    )
    class TaggedProg:
        pass

    catalog = Catalog()
    catalog.register_plugin(
        Plugin(
            key="creg.tags",
            version="1.0.0",
            contracts=(PingContract,),
            operations=(TaggedOp,),
            coordinators=(TaggedProg,),
        )
    )
    catalog.validate()

    # Tags filter applies to both ops and programs.
    fast_keys = {
        c.key
        for c in catalog.callables_implementing(
            "creg.ping@1", requires=SlotRequires(tags=("fast",))
        )
    }
    assert fast_keys == {"creg.tagged_op@1", "creg.tagged_prog@1"}
    safe_keys = {
        c.key
        for c in catalog.callables_implementing(
            "creg.ping@1", requires=SlotRequires(tags=("safe",))
        )
    }
    assert safe_keys == {"creg.tagged_op@1"}

    # Effects / mediation constraints exclude Programs fail-closed.
    assert {
        c.key
        for c in catalog.callables_implementing(
            "creg.ping@1", requires=SlotRequires(effects_in=(Effects.PURE,))
        )
    } == {"creg.tagged_op@1"}
    assert {
        c.key
        for c in catalog.callables_implementing(
            "creg.ping@1", requires=SlotRequires(mediation_in=(Mediation.FULL,))
        )
    } == {"creg.tagged_op@1"}


def test_shape_rule_preserves_empty_schema_override():
    class DynCfg(BaseModel):
        out_schema: dict[str, object] | None = None

    @operation_type(
        "creg.empty_schema_op@1",
        implements=PingContract,
        config=DynCfg,
        shape_rules=(
            ShapeRule(
                when=(ConfigCondition(path="out_schema", op=ConditionOp.EXISTS),),
                output_schema_field="out_schema",
            ),
        ),
    )
    class EmptySchemaOp:
        pass

    catalog = Catalog()
    catalog.register_plugin(
        Plugin(
            key="creg.empty_schema",
            version="1.0.0",
            contracts=(PingContract,),
            operations=(EmptySchemaOp,),
        )
    )
    catalog.validate()

    effective = catalog.evaluate_shape("creg.empty_schema_op@1", {"out_schema": {}})
    assert effective.output_schema == {}
