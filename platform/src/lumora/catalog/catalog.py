"""Unified v4 Catalog: registries, nominal compatibility, adapters, and ShapeRules (DP2)."""

import threading
from collections.abc import Iterable, Mapping
from typing import Any, Literal

from pydantic import BaseModel, JsonValue

from lumora.catalog.adapters import ContractAdapterEngine
from lumora.catalog.compatibility import (
    contract_satisfies as _contract_satisfies,
)
from lumora.catalog.compatibility import (
    find_adapter as _find_adapter,
)
from lumora.catalog.compatibility import (
    matches_slot_requires as _matches_slot_requires,
)
from lumora.catalog.compatibility import (
    port_satisfies as _port_satisfies,
)
from lumora.catalog.descriptors import (
    ContractDescriptor,
    CoordinatorDescriptor,
    HostPortDescriptor,
    InstalledPluginRecord,
    OperationDescriptor,
    PortDescriptor,
    ResourceDescriptor,
)
from lumora.catalog.errors import (
    DuplicateRegistrationError,
    TrustTierViolationError,
    UnknownDescriptorError,
)
from lumora.catalog.loader import (
    CatalogLoader,
    ManifestVerifier,
    RoleKind,
    Tier1RuntimeBindings,
)
from lumora.catalog.shapes import ShapeRuleEngine
from lumora.catalog.validation import validate_catalog_graph
from lumora.sdk import (
    BearerAuth,
    ChatModel,
    ConnectionTokenPort,
    ContractAdapter,
    DocumentRetriever,
    EffectiveShape,
    HttpAuth,
    HttpClientPool,
    Plugin,
    PolicyPreset,
    SlotRequires,
    SshTransport,
    SubprocessRunner,
    ToolSource,
    TrustTier,
    WorkspaceFiles,
)

CORE_SDK_PLUGIN = Plugin(
    key="lumora.sdk",
    version="1.0.0",
    ports=(ToolSource, HttpAuth, BearerAuth, ChatModel, DocumentRetriever),
    host_ports=(
        HttpClientPool,
        SshTransport,
        SubprocessRunner,
        WorkspaceFiles,
        ConnectionTokenPort,
    ),
)


def _stage_unique[T: BaseModel](
    existing: Mapping[str, T],
    items: Iterable[tuple[str, T]],
    *,
    kind: str,
) -> dict[str, T]:
    staged: dict[str, T] = {}
    for key, value in items:
        if key in existing or key in staged:
            raise DuplicateRegistrationError(f"Duplicate {kind} registration for key {key!r}")
        staged[key] = value.model_copy(deep=True)
    return staged


class Catalog:
    """Authoritative registry for ports, contracts, adapters, resources, ops, and coordinators."""

    def __init__(
        self,
        *,
        loader: CatalogLoader | None = None,
        shape_engine: ShapeRuleEngine | None = None,
        adapter_engine: ContractAdapterEngine | None = None,
        include_core_ports: bool = True,
    ) -> None:
        self._loader = loader or CatalogLoader()
        self._shape_engine = shape_engine or ShapeRuleEngine()
        self._adapter_engine = adapter_engine or ContractAdapterEngine()
        self._lock = threading.RLock()

        self._plugins: dict[str, InstalledPluginRecord] = {}
        self._ports: dict[str, PortDescriptor] = {}
        self._host_ports: dict[str, HostPortDescriptor] = {}
        self._contracts: dict[str, ContractDescriptor] = {}
        self._adapters: dict[str, ContractAdapter] = {}
        self._resources: dict[str, ResourceDescriptor] = {}
        self._operations: dict[str, OperationDescriptor] = {}
        self._coordinators: dict[str, CoordinatorDescriptor] = {}
        self._policy_presets: list[PolicyPreset] = []

        self._runtime_ports: dict[str, type] = {}
        self._runtime_host_ports: dict[str, type] = {}
        self._runtime_contracts: dict[str, type] = {}
        self._runtime_resources: dict[str, Any] = {}
        self._runtime_operations: dict[str, Any] = {}
        self._runtime_coordinators: dict[str, Any] = {}
        self._runtime_config_models: dict[tuple[RoleKind, str], type[BaseModel]] = {}

        if include_core_ports:
            self.register_plugin(CORE_SDK_PLUGIN)

    @property
    def adapter_engine(self) -> ContractAdapterEngine:
        return self._adapter_engine

    def register_plugin(self, plugin: Plugin) -> InstalledPluginRecord:
        record, bindings = self._loader.load_tier1_plugin(plugin)
        return self._commit_registration(record, bindings)

    def register_tier1_module(
        self,
        module_path: str,
        *,
        attr: str = "PLUGIN",
    ) -> InstalledPluginRecord:
        record, bindings = self._loader.load_tier1_module(module_path, attr=attr)
        return self._commit_registration(record, bindings)

    def register_manifest(
        self,
        raw_json: bytes | str,
        *,
        verifier: ManifestVerifier,
    ) -> InstalledPluginRecord:
        record = self._loader.load_tier2_manifest(raw_json, verifier=verifier)
        return self._commit_registration(record, bindings=None)

    def _commit_registration(
        self,
        record: InstalledPluginRecord,
        bindings: Tier1RuntimeBindings | None = None,
    ) -> InstalledPluginRecord:
        if record.trust_tier is TrustTier.UNTRUSTED_SANDBOX and bindings is not None:
            raise TrustTierViolationError(
                f"Tier-2 plugin {record.key!r} cannot register Control-Plane Python bindings (S-02)"
            )
        with self._lock:
            if record.key in self._plugins:
                raise DuplicateRegistrationError(f"Duplicate plugin registration {record.key!r}")

            staged = record.model_copy(deep=True)
            staged_ports = _stage_unique(
                self._ports, ((p.key, p) for p in staged.ports), kind="port"
            )
            staged_hp = _stage_unique(
                self._host_ports, ((hp.key, hp) for hp in staged.host_ports), kind="host_port"
            )
            staged_contracts = _stage_unique(
                self._contracts, ((c.key, c) for c in staged.contracts), kind="contract"
            )
            staged_adapters = _stage_unique(
                self._adapters, ((a.key, a) for a in staged.adapters), kind="contract_adapter"
            )
            staged_resources = _stage_unique(
                self._resources, ((r.key, r) for r in staged.resources), kind="resource"
            )
            staged_ops = _stage_unique(
                self._operations, ((o.key, o) for o in staged.operations), kind="operation"
            )
            staged_coords = _stage_unique(
                self._coordinators, ((c.key, c) for c in staged.coordinators), kind="coordinator"
            )
            staged_presets = [p.model_copy(deep=True) for p in staged.policy_presets]

            self._plugins[staged.key] = staged
            self._ports.update(staged_ports)
            self._host_ports.update(staged_hp)
            self._contracts.update(staged_contracts)
            self._adapters.update(staged_adapters)
            self._resources.update(staged_resources)
            self._operations.update(staged_ops)
            self._coordinators.update(staged_coords)
            self._policy_presets.extend(staged_presets)
            if bindings is not None:
                self._runtime_ports.update(bindings.ports)
                self._runtime_host_ports.update(bindings.host_ports)
                self._runtime_contracts.update(bindings.contracts)
                self._runtime_resources.update(bindings.resources)
                self._runtime_operations.update(bindings.operations)
                self._runtime_coordinators.update(bindings.coordinators)
                self._runtime_config_models.update(bindings.config_models)
            return staged.model_copy(deep=True)

    def validate(self) -> None:
        """Verify all cross-references and acyclicity across registered plugins."""
        with self._lock:
            validate_catalog_graph(
                ports=self._ports,
                host_ports=self._host_ports,
                contracts=self._contracts,
                adapters=self._adapters,
                resources=self._resources,
                operations=self._operations,
                coordinators=self._coordinators,
            )

    def _get_copy[T: BaseModel](self, table: Mapping[str, T], key: str, *, kind: str) -> T:
        with self._lock:
            if key not in table:
                raise UnknownDescriptorError(f"Unknown {kind} {key!r}")
            return table[key].model_copy(deep=True)

    def _list_copies[T: BaseModel](self, items: Iterable[T]) -> tuple[T, ...]:
        with self._lock:
            return tuple(item.model_copy(deep=True) for item in items)

    def plugin(self, key: str) -> InstalledPluginRecord:
        return self._get_copy(self._plugins, key, kind="plugin")

    def plugins(self) -> tuple[InstalledPluginRecord, ...]:
        return self._list_copies(self._plugins.values())

    def port(self, key: str) -> PortDescriptor:
        return self._get_copy(self._ports, key, kind="port")

    def ports(self) -> tuple[PortDescriptor, ...]:
        return self._list_copies(self._ports.values())

    def host_port(self, key: str) -> HostPortDescriptor:
        return self._get_copy(self._host_ports, key, kind="host_port")

    def host_ports(self) -> tuple[HostPortDescriptor, ...]:
        return self._list_copies(self._host_ports.values())

    def contract(self, key: str) -> ContractDescriptor:
        return self._get_copy(self._contracts, key, kind="contract")

    def contracts(self) -> tuple[ContractDescriptor, ...]:
        return self._list_copies(self._contracts.values())

    def adapter(self, key: str) -> ContractAdapter:
        return self._get_copy(self._adapters, key, kind="contract_adapter")

    def adapters(self) -> tuple[ContractAdapter, ...]:
        return self._list_copies(self._adapters.values())

    def resource(self, key: str) -> ResourceDescriptor:
        return self._get_copy(self._resources, key, kind="resource")

    def resources(self) -> tuple[ResourceDescriptor, ...]:
        return self._list_copies(self._resources.values())

    def operation(self, key: str) -> OperationDescriptor:
        return self._get_copy(self._operations, key, kind="operation")

    def operations(self) -> tuple[OperationDescriptor, ...]:
        return self._list_copies(self._operations.values())

    def coordinator(self, key: str) -> CoordinatorDescriptor:
        return self._get_copy(self._coordinators, key, kind="coordinator")

    def coordinators(self) -> tuple[CoordinatorDescriptor, ...]:
        return self._list_copies(self._coordinators.values())

    def policy_presets(self) -> tuple[PolicyPreset, ...]:
        return self._list_copies(self._policy_presets)

    def port_satisfies(self, provided_key: str, required_key: str) -> bool:
        with self._lock:
            return _port_satisfies(self._ports, provided_key, required_key)

    def contract_satisfies(self, provided_key: str, required_key: str) -> bool:
        with self._lock:
            return _contract_satisfies(self._contracts, provided_key, required_key)

    def find_adapter(self, source_contract: str, target_contract: str) -> ContractAdapter | None:
        with self._lock:
            return _find_adapter(self._contracts, self._adapters, source_contract, target_contract)

    def resources_providing(self, port_key: str) -> tuple[ResourceDescriptor, ...]:
        """Return all Resources providing ``port_key`` (directly or via @port extends=)."""
        with self._lock:
            if port_key not in self._ports:
                raise UnknownDescriptorError(f"Unknown port {port_key!r}")
            return tuple(
                res.model_copy(deep=True)
                for res in self._resources.values()
                if any(
                    _port_satisfies(self._ports, provided, port_key) for provided in res.provides
                )
            )

    def callables_implementing(
        self,
        contract_key: str,
        *,
        kind: Literal["any", "operation", "program"] = "any",
        requires: SlotRequires | None = None,
        include_adapted: bool = False,
    ) -> tuple[OperationDescriptor | CoordinatorDescriptor, ...]:
        """Return Operations and/or Programs implementing ``contract_key`` (K-07, K-12)."""
        with self._lock:
            if contract_key not in self._contracts:
                raise UnknownDescriptorError(f"Unknown contract {contract_key!r}")

            def _satisfies_target(implemented_key: str) -> bool:
                return _contract_satisfies(self._contracts, implemented_key, contract_key) or (
                    include_adapted
                    and _find_adapter(
                        self._contracts, self._adapters, implemented_key, contract_key
                    )
                    is not None
                )

            matches: list[OperationDescriptor | CoordinatorDescriptor] = []
            if kind in ("any", "operation"):
                for op in self._operations.values():
                    if any(
                        _satisfies_target(impl)
                        and _matches_slot_requires(self._contracts, op, impl, requires)
                        for impl in op.implements
                    ):
                        matches.append(op.model_copy(deep=True))
            if kind in ("any", "program"):
                for coord in self._coordinators.values():
                    if _satisfies_target(coord.implements) and _matches_slot_requires(
                        self._contracts, coord, coord.implements, requires
                    ):
                        matches.append(coord.model_copy(deep=True))
            return tuple(matches)

    def evaluate_shape(
        self,
        operation_key: str,
        config: Mapping[str, JsonValue],
    ) -> EffectiveShape:
        with self._lock:
            return self._shape_engine.evaluate(
                self.operation(operation_key), config, contract_lookup=self.contract
            )

    def _require_tier1[K, V](
        self,
        trust_tier: TrustTier,
        table: Mapping[K, V],
        lookup_key: K,
        *,
        label: str,
        key: str,
    ) -> V:
        if trust_tier is not TrustTier.TRUSTED_CODE or lookup_key not in table:
            raise TrustTierViolationError(
                f"{label} {key!r} is Tier-2 ({trust_tier.value}) and has no "
                "Control-Plane Python runtime binding (S-02)"
            )
        return table[lookup_key]

    def runtime_port(self, key: str) -> type:
        with self._lock:
            return self._require_tier1(
                self.port(key).trust_tier, self._runtime_ports, key, label="Port", key=key
            )

    def runtime_host_port(self, key: str) -> type:
        with self._lock:
            return self._require_tier1(
                self.host_port(key).trust_tier,
                self._runtime_host_ports,
                key,
                label="Host port",
                key=key,
            )

    def runtime_contract(self, key: str) -> type:
        with self._lock:
            return self._require_tier1(
                self.contract(key).trust_tier,
                self._runtime_contracts,
                key,
                label="Contract",
                key=key,
            )

    def runtime_resource(self, key: str) -> Any:
        with self._lock:
            return self._require_tier1(
                self.resource(key).trust_tier,
                self._runtime_resources,
                key,
                label="Resource",
                key=key,
            )

    def runtime_operation(self, key: str) -> Any:
        with self._lock:
            return self._require_tier1(
                self.operation(key).trust_tier,
                self._runtime_operations,
                key,
                label="Operation",
                key=key,
            )

    def runtime_coordinator(self, key: str) -> Any:
        with self._lock:
            return self._require_tier1(
                self.coordinator(key).trust_tier,
                self._runtime_coordinators,
                key,
                label="Coordinator",
                key=key,
            )

    def runtime_config_model(self, role: RoleKind, key: str) -> type[BaseModel]:
        with self._lock:
            if role == "resource":
                tier = self.resource(key).trust_tier
            elif role == "operation":
                tier = self.operation(key).trust_tier
            elif role == "coordinator":
                tier = self.coordinator(key).trust_tier
            else:
                raise UnknownDescriptorError(f"Unknown role {role!r}")
            return self._require_tier1(
                tier,
                self._runtime_config_models,
                (role, key),
                label=role.capitalize(),
                key=key,
            )
