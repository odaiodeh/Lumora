"""Lumora v4-Final Catalog (DP2): Tier-1/Tier-2 loader, registries, and ShapeRule engine."""

from lumora.catalog.adapters import ContractAdapterEngine, evaluate_mapping
from lumora.catalog.catalog import CORE_SDK_PLUGIN, Catalog
from lumora.catalog.descriptors import (
    ContractDescriptor,
    CoordinatorDescriptor,
    HostPortDescriptor,
    InstalledPluginRecord,
    OperationDescriptor,
    PortDescriptor,
    RefFieldDescriptor,
    ResourceDescriptor,
    SlotFieldDescriptor,
)
from lumora.catalog.errors import (
    AdapterResolutionError,
    CatalogError,
    ContractCompatibilityError,
    DuplicateRegistrationError,
    ShapeRuleError,
    TrustTierViolationError,
    UnknownDescriptorError,
)
from lumora.catalog.introspection import (
    introspect_config_model,
    introspect_config_schema,
    plugin_to_manifest,
)
from lumora.catalog.loader import (
    CatalogLoader,
    ManifestVerifier,
    RoleKind,
    Tier1RuntimeBindings,
    canonical_manifest_bytes,
)
from lumora.catalog.shapes import ShapeRuleEngine

__all__ = [
    "AdapterResolutionError",
    "CORE_SDK_PLUGIN",
    "Catalog",
    "CatalogError",
    "CatalogLoader",
    "ContractAdapterEngine",
    "ContractCompatibilityError",
    "ContractDescriptor",
    "CoordinatorDescriptor",
    "DuplicateRegistrationError",
    "HostPortDescriptor",
    "InstalledPluginRecord",
    "ManifestVerifier",
    "OperationDescriptor",
    "PortDescriptor",
    "RefFieldDescriptor",
    "ResourceDescriptor",
    "RoleKind",
    "ShapeRuleEngine",
    "ShapeRuleError",
    "SlotFieldDescriptor",
    "Tier1RuntimeBindings",
    "TrustTierViolationError",
    "UnknownDescriptorError",
    "canonical_manifest_bytes",
    "evaluate_mapping",
    "introspect_config_model",
    "introspect_config_schema",
    "plugin_to_manifest",
]
