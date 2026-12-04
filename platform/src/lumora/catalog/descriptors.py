"""Pure-data catalog descriptors shared identically by Tier-1 and Tier-2 plugins."""

from pydantic import Field, JsonValue

from lumora.sdk import (
    ContractAdapter,
    ContractMetadata,
    Effects,
    HostPortMetadata,
    Mediation,
    PolicyPreset,
    PortMetadata,
    Scope,
    SdkModel,
    ShapeRule,
    SlotRequires,
    TrustTier,
)


class RefFieldDescriptor(SdkModel):
    """Extracted metadata for a single Ref[Port] field inside a Resource or Operation config."""

    path: str
    port_key: str
    scope: Scope = Scope.ATTEMPT_SHARED
    required: bool = True
    is_collection: bool = False
    segments: tuple[str, ...] = ()


class SlotFieldDescriptor(SdkModel):
    """Extracted metadata for a Slot[C] or ProgramSlot[C] field inside a Coordinator config."""

    path: str
    contract_key: str
    program_only: bool = False
    requires: SlotRequires | None = None
    required: bool = True
    is_collection: bool = False
    segments: tuple[str, ...] = ()


class PortDescriptor(SdkModel):
    """Registered @port descriptor in the catalog."""

    metadata: PortMetadata
    plugin_key: str
    trust_tier: TrustTier

    @property
    def key(self) -> str:
        return self.metadata.key


class HostPortDescriptor(SdkModel):
    """Registered @host_port descriptor in the catalog."""

    metadata: HostPortMetadata
    plugin_key: str
    trust_tier: TrustTier

    @property
    def key(self) -> str:
        return self.metadata.key


class ContractDescriptor(SdkModel):
    """Registered @contract descriptor in the catalog."""

    metadata: ContractMetadata
    plugin_key: str
    trust_tier: TrustTier

    @property
    def key(self) -> str:
        return self.metadata.key


class ResourceDescriptor(SdkModel):
    """Pure-data catalog entry for a @resource_type."""

    key: str
    provides: tuple[str, ...]
    config_schema: dict[str, JsonValue]
    ref_fields: tuple[RefFieldDescriptor, ...] = ()
    host_ports: tuple[str, ...] = ()
    supports_probe: bool = False
    title: str = ""
    description: str = ""
    plugin_key: str
    trust_tier: TrustTier


class OperationDescriptor(SdkModel):
    """Pure-data catalog entry for an @operation_type."""

    key: str
    implements: tuple[str, ...]
    config_schema: dict[str, JsonValue]
    ref_fields: tuple[RefFieldDescriptor, ...] = ()
    effects: Effects = Effects.UNSAFE
    mediation: Mediation = Mediation.NONE
    host_ports: tuple[str, ...] = ()
    shape_rules: tuple[ShapeRule, ...] = ()
    supports_reconcile: bool = False
    tags: tuple[str, ...] = ()
    title: str = ""
    description: str = ""
    plugin_key: str
    trust_tier: TrustTier


class CoordinatorDescriptor(SdkModel):
    """Pure-data catalog entry for a @coordinator_type."""

    key: str
    implements: str
    config_schema: dict[str, JsonValue]
    slot_fields: tuple[SlotFieldDescriptor, ...] = ()
    tags: tuple[str, ...] = ()
    title: str = ""
    description: str = ""
    plugin_key: str
    trust_tier: TrustTier


class InstalledPluginRecord(SdkModel):
    """Pure-data summary of an installed Tier-1 or Tier-2 plugin."""

    key: str
    version: str
    trust_tier: TrustTier
    ports: tuple[PortDescriptor, ...] = ()
    host_ports: tuple[HostPortDescriptor, ...] = ()
    contracts: tuple[ContractDescriptor, ...] = ()
    adapters: tuple[ContractAdapter, ...] = ()
    resources: tuple[ResourceDescriptor, ...] = ()
    operations: tuple[OperationDescriptor, ...] = ()
    coordinators: tuple[CoordinatorDescriptor, ...] = ()
    policy_presets: tuple[PolicyPreset, ...] = Field(default_factory=tuple)
