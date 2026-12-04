"""Plugin declarations, TrustTier, PolicyPreset, and pure-data PluginManifest (S-01, S-02)."""

from dataclasses import dataclass, field
from enum import StrEnum
from typing import Annotated, Any, Literal

from pydantic import Field, JsonValue, model_validator

from lumora.sdk.contracts import (
    Contract,
    ContractAdapter,
    ContractMetadata,
    get_contract_metadata,
    is_contract,
)
from lumora.sdk.effects import Effects, Mediation
from lumora.sdk.keys import SdkModel, validate_identifier, validate_semver, validate_versioned_key
from lumora.sdk.ports import (
    HostPortMetadata,
    PortMetadata,
    get_host_port_metadata,
    get_port_metadata,
    is_host_port,
    is_port,
)
from lumora.sdk.roles import (
    get_coordinator_spec,
    get_operation_spec,
    get_resource_spec,
    is_coordinator_type,
    is_operation_type,
    is_resource_type,
)
from lumora.sdk.shapes import ShapeRule


class TrustTier(StrEnum):
    """Plugin containment tier enforced by CatalogLoader and AdmissionPolicy (S-02)."""

    TRUSTED_CODE = "trusted_code"
    UNTRUSTED_SANDBOX = "untrusted_sandbox"


class RequireNamespaceIssuer(SdkModel):
    """PolicyPreset restricting privileged namespaces/contracts to trusted issuers (S-01)."""

    kind: Literal["require_namespace_issuer"] = "require_namespace_issuer"
    namespace: str
    allowed_issuers: tuple[str, ...] = ()

    @model_validator(mode="after")
    def _validate(self) -> RequireNamespaceIssuer:
        validate_identifier(self.namespace, kind="namespace")
        if any(not issuer.strip() for issuer in self.allowed_issuers):
            raise ValueError("allowed_issuers entries must be non-empty")
        return self


class IsolateHostPorts(SdkModel):
    """PolicyPreset confining sensitive @host_port usage to allowed placements (S-01)."""

    kind: Literal["isolate_host_ports"] = "isolate_host_ports"
    host_ports: tuple[str, ...]
    allowed_placements: tuple[str, ...] = ("sandboxed",)

    @model_validator(mode="after")
    def _validate(self) -> IsolateHostPorts:
        if not self.host_ports:
            raise ValueError("IsolateHostPorts requires at least one host_port key")
        for hp in self.host_ports:
            validate_versioned_key(hp, kind="host_port")
        if not self.allowed_placements or any(not p.strip() for p in self.allowed_placements):
            raise ValueError("allowed_placements must contain non-empty placement names")
        return self


class RequireSandboxedMediation(SdkModel):
    """PolicyPreset enforcing sandboxed containment for Mediation.NONE operations (S-01)."""

    kind: Literal["require_sandboxed_mediation"] = "require_sandboxed_mediation"
    deny_privileged_host_ports: bool = True


type PolicyPreset = Annotated[
    RequireNamespaceIssuer | IsolateHostPorts | RequireSandboxedMediation,
    Field(discriminator="kind"),
]


class ManifestResource(SdkModel):
    """Pure-JSON resource declaration inside a PluginManifest (Tier-2 safe)."""

    key: str
    provides: tuple[str, ...]
    config_schema: dict[str, JsonValue]
    host_ports: tuple[str, ...] = ()
    supports_probe: bool = False
    title: str = ""
    description: str = ""

    @model_validator(mode="after")
    def _validate(self) -> ManifestResource:
        validate_versioned_key(self.key, kind="resource_type")
        if not self.provides:
            raise ValueError(f"ManifestResource {self.key!r} must provide at least one @port")
        for port_key in self.provides:
            validate_versioned_key(port_key, kind="port")
        for hp_key in self.host_ports:
            validate_versioned_key(hp_key, kind="host_port")
        return self


class ManifestOperation(SdkModel):
    """Pure-JSON operation declaration inside a PluginManifest (Tier-2 safe)."""

    key: str
    implements: tuple[str, ...]
    config_schema: dict[str, JsonValue]
    effects: Effects = Effects.UNSAFE
    mediation: Mediation = Mediation.NONE
    host_ports: tuple[str, ...] = ()
    shape_rules: tuple[ShapeRule, ...] = ()
    supports_reconcile: bool = False
    tags: tuple[str, ...] = ()
    title: str = ""
    description: str = ""

    @model_validator(mode="after")
    def _validate(self) -> ManifestOperation:
        validate_versioned_key(self.key, kind="operation_type")
        if not self.implements:
            raise ValueError(f"ManifestOperation {self.key!r} must implement at least one contract")
        for contract_key in self.implements:
            validate_versioned_key(contract_key, kind="contract")
        for hp in self.host_ports:
            validate_versioned_key(hp, kind="host_port")
        impl_set = set(self.implements)
        for rule in self.shape_rules:
            if rule.contract is not None and rule.contract not in impl_set:
                raise ValueError(
                    f"ShapeRule contract {rule.contract!r} not in {self.key!r} implements"
                )
        return self


class ManifestCoordinator(SdkModel):
    """Pure-JSON coordinator declaration inside a PluginManifest (Tier-2 safe)."""

    key: str
    implements: str
    config_schema: dict[str, JsonValue]
    tags: tuple[str, ...] = ()
    title: str = ""
    description: str = ""

    @model_validator(mode="after")
    def _validate(self) -> ManifestCoordinator:
        validate_versioned_key(self.key, kind="coordinator_type")
        validate_versioned_key(self.implements, kind="contract")
        return self


class PluginManifest(SdkModel):
    """Pure-JSON plugin manifest for Tier-2 UNTRUSTED_SANDBOX registration & export (S-02)."""

    key: str
    version: str
    trust_tier: TrustTier = TrustTier.UNTRUSTED_SANDBOX
    signature: str | None = None
    ports: tuple[PortMetadata, ...] = ()
    host_ports: tuple[HostPortMetadata, ...] = ()
    contracts: tuple[ContractMetadata, ...] = ()
    adapters: tuple[ContractAdapter, ...] = ()
    resources: tuple[ManifestResource, ...] = ()
    operations: tuple[ManifestOperation, ...] = ()
    coordinators: tuple[ManifestCoordinator, ...] = ()
    policy_presets: tuple[PolicyPreset, ...] = ()

    @model_validator(mode="after")
    def _validate_manifest(self) -> PluginManifest:
        validate_identifier(self.key, kind="plugin key")
        validate_semver(self.version)
        return self


@dataclass(frozen=True)
class Plugin:
    """Tier-1 operator-installed Python plugin declaration (S-01, S-02)."""

    key: str
    version: str
    trust_tier: TrustTier = TrustTier.TRUSTED_CODE
    ports: tuple[type, ...] = ()
    host_ports: tuple[type, ...] = ()
    contracts: tuple[type[Contract[Any, Any, Any]], ...] = ()
    adapters: tuple[ContractAdapter, ...] = ()
    resources: tuple[Any, ...] = ()
    operations: tuple[Any, ...] = ()
    coordinators: tuple[Any, ...] = ()
    policy_presets: tuple[PolicyPreset, ...] = field(default_factory=tuple)

    def __post_init__(self) -> None:
        validate_identifier(self.key, kind="plugin key")
        validate_semver(self.version)
        if self.trust_tier is not TrustTier.TRUSTED_CODE:
            raise ValueError(
                "Python Plugin instances are restricted to TrustTier.TRUSTED_CODE; "
                "Tier-2 plugins must register via signed JSON PluginManifest (S-02)"
            )
        seen_ports: set[str] = set()
        for item in self.ports:
            if not is_port(item):
                raise TypeError(f"Plugin {self.key!r} port entry {item!r} is not @port-decorated")
            key = get_port_metadata(item).key
            if key in seen_ports:
                raise ValueError(f"Duplicate @port {key!r} in plugin {self.key!r}")
            seen_ports.add(key)

        seen_host_ports: set[str] = set()
        for item in self.host_ports:
            if not is_host_port(item):
                raise TypeError(
                    f"Plugin {self.key!r} host_port entry {item!r} is not @host_port-decorated"
                )
            key = get_host_port_metadata(item).key
            if key in seen_host_ports:
                raise ValueError(f"Duplicate @host_port {key!r} in plugin {self.key!r}")
            seen_host_ports.add(key)

        seen_contracts: set[str] = set()
        for item in self.contracts:
            if not is_contract(item):
                raise TypeError(
                    f"Plugin {self.key!r} contract entry {item!r} is not @contract-decorated"
                )
            key = get_contract_metadata(item).key
            if key in seen_contracts:
                raise ValueError(f"Duplicate @contract {key!r} in plugin {self.key!r}")
            seen_contracts.add(key)

        seen_adapters: set[str] = set()
        for adapter in self.adapters:
            if not isinstance(adapter, ContractAdapter):
                raise TypeError(f"Plugin {self.key!r} adapter {adapter!r} is not a ContractAdapter")
            if adapter.key in seen_adapters:
                raise ValueError(
                    f"Duplicate ContractAdapter {adapter.key!r} in plugin {self.key!r}"
                )
            seen_adapters.add(adapter.key)

        seen_resources: set[str] = set()
        for res in self.resources:
            if not is_resource_type(res):
                raise TypeError(
                    f"Plugin {self.key!r} resource {res!r} is not @resource_type-decorated"
                )
            key = get_resource_spec(res).key
            if key in seen_resources:
                raise ValueError(f"Duplicate @resource_type {key!r} in plugin {self.key!r}")
            seen_resources.add(key)

        seen_operations: set[str] = set()
        for op in self.operations:
            if not is_operation_type(op):
                raise TypeError(
                    f"Plugin {self.key!r} operation {op!r} is not @operation_type-decorated"
                )
            key = get_operation_spec(op).key
            if key in seen_operations:
                raise ValueError(f"Duplicate @operation_type {key!r} in plugin {self.key!r}")
            seen_operations.add(key)

        seen_coordinators: set[str] = set()
        for coord in self.coordinators:
            if not is_coordinator_type(coord):
                raise TypeError(
                    f"Plugin {self.key!r} coordinator {coord!r} is not @coordinator_type-decorated"
                )
            key = get_coordinator_spec(coord).key
            if key in seen_coordinators:
                raise ValueError(f"Duplicate @coordinator_type {key!r} in plugin {self.key!r}")
            seen_coordinators.add(key)
