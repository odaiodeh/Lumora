"""Tier-1 Python and Tier-2 signed-JSON manifest plugin loader (S-02)."""

import json
from dataclasses import dataclass, field
from importlib import import_module
from typing import Any, Literal, Protocol

from pydantic import BaseModel

from lumora.catalog.descriptors import (
    ContractDescriptor,
    CoordinatorDescriptor,
    HostPortDescriptor,
    InstalledPluginRecord,
    OperationDescriptor,
    PortDescriptor,
    ResourceDescriptor,
)
from lumora.catalog.errors import CatalogError, TrustTierViolationError
from lumora.catalog.introspection import introspect_config_model, introspect_config_schema
from lumora.sdk import (
    Plugin,
    PluginManifest,
    TrustTier,
    get_config_model,
    get_contract_metadata,
    get_coordinator_spec,
    get_host_port_metadata,
    get_operation_spec,
    get_port_metadata,
    get_reconcile_handler,
    get_resource_spec,
)


class ManifestVerifier(Protocol):
    """Port verifying cryptographic signatures on Tier-2 UNTRUSTED_SANDBOX manifests."""

    def verify(self, canonical_payload: bytes, signature: str) -> bool: ...


def canonical_manifest_bytes(manifest: PluginManifest) -> bytes:
    """Return canonical deterministic JSON bytes of a manifest excluding its signature."""
    payload = manifest.model_dump(mode="json", exclude={"signature"})
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode(
        "utf-8"
    )


type RoleKind = Literal["resource", "operation", "coordinator"]


@dataclass(frozen=True)
class Tier1RuntimeBindings:
    """In-process Python objects extracted strictly from Tier-1 TRUSTED_CODE plugins."""

    ports: dict[str, type] = field(default_factory=dict)
    host_ports: dict[str, type] = field(default_factory=dict)
    contracts: dict[str, type] = field(default_factory=dict)
    resources: dict[str, Any] = field(default_factory=dict)
    operations: dict[str, Any] = field(default_factory=dict)
    coordinators: dict[str, Any] = field(default_factory=dict)
    config_models: dict[tuple[RoleKind, str], type[BaseModel]] = field(default_factory=dict)


class CatalogLoader:
    """Loads Tier-1 Python plugins and Tier-2 signed manifests without executing Tier-2 code."""

    def _load_tier1_resources(
        self, plugin: Plugin, bindings: Tier1RuntimeBindings
    ) -> tuple[ResourceDescriptor, ...]:
        descs: list[ResourceDescriptor] = []
        for res in plugin.resources:
            spec = get_resource_spec(res)
            cfg_model = get_config_model(res)
            schema, ref_fields, slot_fields = introspect_config_model(cfg_model)
            if slot_fields:
                raise CatalogError(f"Resource {spec.key!r} cannot declare Slot fields (K-02)")
            descs.append(
                ResourceDescriptor(
                    key=spec.key,
                    provides=spec.provides,
                    config_schema=schema,
                    ref_fields=ref_fields,
                    host_ports=spec.host_ports,
                    supports_probe=spec.supports_probe,
                    title=spec.title,
                    description=spec.description,
                    plugin_key=plugin.key,
                    trust_tier=plugin.trust_tier,
                )
            )
            bindings.resources[spec.key] = res
            bindings.config_models[("resource", spec.key)] = cfg_model
        return tuple(descs)

    def _load_tier1_operations(
        self, plugin: Plugin, bindings: Tier1RuntimeBindings
    ) -> tuple[OperationDescriptor, ...]:
        descs: list[OperationDescriptor] = []
        for op in plugin.operations:
            spec = get_operation_spec(op)
            cfg_model = get_config_model(op)
            schema, ref_fields, slot_fields = introspect_config_model(cfg_model)
            if slot_fields:
                raise CatalogError(f"Operation {spec.key!r} cannot declare Slot fields (K-02)")
            descs.append(
                OperationDescriptor(
                    key=spec.key,
                    implements=spec.implements,
                    config_schema=schema,
                    ref_fields=ref_fields,
                    effects=spec.effects,
                    mediation=spec.mediation,
                    host_ports=spec.host_ports,
                    shape_rules=spec.shape_rules,
                    supports_reconcile=get_reconcile_handler(op) is not None,
                    tags=spec.tags,
                    title=spec.title,
                    description=spec.description,
                    plugin_key=plugin.key,
                    trust_tier=plugin.trust_tier,
                )
            )
            bindings.operations[spec.key] = op
            bindings.config_models[("operation", spec.key)] = cfg_model
        return tuple(descs)

    def _load_tier1_coordinators(
        self, plugin: Plugin, bindings: Tier1RuntimeBindings
    ) -> tuple[CoordinatorDescriptor, ...]:
        descs: list[CoordinatorDescriptor] = []
        for coord in plugin.coordinators:
            spec = get_coordinator_spec(coord)
            cfg_model = get_config_model(coord)
            schema, ref_fields, slot_fields = introspect_config_model(cfg_model)
            if ref_fields:
                raise CatalogError(f"Coordinator {spec.key!r} cannot declare Ref fields (K-02)")
            descs.append(
                CoordinatorDescriptor(
                    key=spec.key,
                    implements=spec.implements,
                    config_schema=schema,
                    slot_fields=slot_fields,
                    tags=spec.tags,
                    title=spec.title,
                    description=spec.description,
                    plugin_key=plugin.key,
                    trust_tier=plugin.trust_tier,
                )
            )
            bindings.coordinators[spec.key] = coord
            bindings.config_models[("coordinator", spec.key)] = cfg_model
        return tuple(descs)

    def load_tier1_plugin(
        self,
        plugin: Plugin,
    ) -> tuple[InstalledPluginRecord, Tier1RuntimeBindings]:
        if not isinstance(plugin, Plugin):
            raise CatalogError(f"Expected lumora.sdk.Plugin instance, got {type(plugin).__name__}")
        if plugin.trust_tier is not TrustTier.TRUSTED_CODE:
            raise TrustTierViolationError(
                f"Plugin {plugin.key!r} has trust_tier={plugin.trust_tier.value!r}; "
                "only TRUSTED_CODE plugins may load Python objects"
            )
        bindings = Tier1RuntimeBindings()
        ports = []
        for port_cls in plugin.ports:
            meta = get_port_metadata(port_cls)
            ports.append(
                PortDescriptor(metadata=meta, plugin_key=plugin.key, trust_tier=plugin.trust_tier)
            )
            bindings.ports[meta.key] = port_cls

        host_ports = []
        for hp_cls in plugin.host_ports:
            meta = get_host_port_metadata(hp_cls)
            host_ports.append(
                HostPortDescriptor(
                    metadata=meta, plugin_key=plugin.key, trust_tier=plugin.trust_tier
                )
            )
            bindings.host_ports[meta.key] = hp_cls

        contracts = []
        for contract_cls in plugin.contracts:
            meta = get_contract_metadata(contract_cls)
            contracts.append(
                ContractDescriptor(
                    metadata=meta, plugin_key=plugin.key, trust_tier=plugin.trust_tier
                )
            )
            bindings.contracts[meta.key] = contract_cls

        record = InstalledPluginRecord(
            key=plugin.key,
            version=plugin.version,
            trust_tier=plugin.trust_tier,
            ports=tuple(ports),
            host_ports=tuple(host_ports),
            contracts=tuple(contracts),
            adapters=plugin.adapters,
            resources=self._load_tier1_resources(plugin, bindings),
            operations=self._load_tier1_operations(plugin, bindings),
            coordinators=self._load_tier1_coordinators(plugin, bindings),
            policy_presets=plugin.policy_presets,
        )
        return record, bindings

    def load_tier1_module(
        self,
        module_path: str,
        *,
        attr: str = "PLUGIN",
    ) -> tuple[InstalledPluginRecord, Tier1RuntimeBindings]:
        module = import_module(module_path)
        plugin = getattr(module, attr, None)
        if not isinstance(plugin, Plugin):
            raise CatalogError(
                f"Module {module_path!r} attribute {attr!r} is not a lumora.sdk.Plugin"
            )
        return self.load_tier1_plugin(plugin)

    def _load_tier2_roles(
        self, manifest: PluginManifest
    ) -> tuple[
        tuple[ResourceDescriptor, ...],
        tuple[OperationDescriptor, ...],
        tuple[CoordinatorDescriptor, ...],
    ]:
        resources: list[ResourceDescriptor] = []
        for res in manifest.resources:
            ref_fields, slot_fields = introspect_config_schema(res.config_schema)
            if slot_fields:
                raise CatalogError(
                    f"Tier-2 resource {res.key!r} schema cannot declare x-lumora-slot (K-02)"
                )
            resources.append(
                ResourceDescriptor(
                    key=res.key,
                    provides=res.provides,
                    config_schema=res.config_schema,
                    ref_fields=ref_fields,
                    host_ports=res.host_ports,
                    supports_probe=res.supports_probe,
                    title=res.title or res.key,
                    description=res.description,
                    plugin_key=manifest.key,
                    trust_tier=manifest.trust_tier,
                )
            )
        operations: list[OperationDescriptor] = []
        for op in manifest.operations:
            ref_fields, slot_fields = introspect_config_schema(op.config_schema)
            if slot_fields:
                raise CatalogError(
                    f"Tier-2 operation {op.key!r} schema cannot declare x-lumora-slot (K-02)"
                )
            operations.append(
                OperationDescriptor(
                    key=op.key,
                    implements=op.implements,
                    config_schema=op.config_schema,
                    ref_fields=ref_fields,
                    effects=op.effects,
                    mediation=op.mediation,
                    host_ports=op.host_ports,
                    shape_rules=op.shape_rules,
                    supports_reconcile=op.supports_reconcile,
                    tags=op.tags,
                    title=op.title or op.key,
                    description=op.description,
                    plugin_key=manifest.key,
                    trust_tier=manifest.trust_tier,
                )
            )
        coordinators: list[CoordinatorDescriptor] = []
        for coord in manifest.coordinators:
            ref_fields, slot_fields = introspect_config_schema(coord.config_schema)
            if ref_fields:
                raise CatalogError(
                    f"Tier-2 coordinator {coord.key!r} schema cannot declare x-lumora-ref (K-02)"
                )
            coordinators.append(
                CoordinatorDescriptor(
                    key=coord.key,
                    implements=coord.implements,
                    config_schema=coord.config_schema,
                    slot_fields=slot_fields,
                    tags=coord.tags,
                    title=coord.title or coord.key,
                    description=coord.description,
                    plugin_key=manifest.key,
                    trust_tier=manifest.trust_tier,
                )
            )
        return tuple(resources), tuple(operations), tuple(coordinators)

    def load_tier2_manifest(
        self,
        raw_json: bytes | str,
        *,
        verifier: ManifestVerifier,
    ) -> InstalledPluginRecord:
        """Parse and verify a signed Tier-2 manifest with ZERO Python import/execution (S-02)."""
        manifest = PluginManifest.model_validate_json(raw_json)
        if manifest.trust_tier is not TrustTier.UNTRUSTED_SANDBOX:
            raise TrustTierViolationError(
                f"Tier-2 manifest loader only accepts TrustTier.UNTRUSTED_SANDBOX, "
                f"got {manifest.trust_tier.value!r} for {manifest.key!r}"
            )
        if not manifest.signature or not manifest.signature.strip():
            raise TrustTierViolationError(
                f"Tier-2 plugin manifest {manifest.key!r} is missing a signature (S-02)"
            )
        if not verifier.verify(canonical_manifest_bytes(manifest), manifest.signature):
            raise TrustTierViolationError(
                f"Tier-2 plugin manifest {manifest.key!r} failed signature verification (S-02)"
            )
        resources, operations, coordinators = self._load_tier2_roles(manifest)
        return InstalledPluginRecord(
            key=manifest.key,
            version=manifest.version,
            trust_tier=manifest.trust_tier,
            ports=tuple(
                PortDescriptor(
                    metadata=meta, plugin_key=manifest.key, trust_tier=manifest.trust_tier
                )
                for meta in manifest.ports
            ),
            host_ports=tuple(
                HostPortDescriptor(
                    metadata=meta, plugin_key=manifest.key, trust_tier=manifest.trust_tier
                )
                for meta in manifest.host_ports
            ),
            contracts=tuple(
                ContractDescriptor(
                    metadata=meta, plugin_key=manifest.key, trust_tier=manifest.trust_tier
                )
                for meta in manifest.contracts
            ),
            adapters=manifest.adapters,
            resources=resources,
            operations=operations,
            coordinators=coordinators,
            policy_presets=manifest.policy_presets,
        )
