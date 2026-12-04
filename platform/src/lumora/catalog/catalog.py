"""Unified v4 Catalog: registries, nominal compatibility, adapters, and ShapeRules (DP2)."""

import threading
from collections.abc import Iterable, Mapping
from typing import Any, Literal

from pydantic import BaseModel, JsonValue

from lumora.catalog.adapters import ContractAdapterEngine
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
    ContractCompatibilityError,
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
from lumora.sdk import (
    BearerAuth,
    ChatModel,
    ContractAdapter,
    DocumentRetriever,
    EffectiveShape,
    HttpAuth,
    HttpClientPool,
    Plugin,
    PolicyPreset,
    SlotRequires,
    SshTransport,
    ToolSource,
    TrustTier,
)

CORE_SDK_PLUGIN = Plugin(
    key="lumora.sdk",
    version="1.0.0",
    ports=(ToolSource, HttpAuth, BearerAuth, ChatModel, DocumentRetriever),
    host_ports=(HttpClientPool, SshTransport),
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

            # Stage and validate everything (including intra-record duplicates) before committing.
            staged_record = record.model_copy(deep=True)
            staged_ports = _stage_unique(
                self._ports, ((p.key, p) for p in staged_record.ports), kind="port"
            )
            staged_host_ports = _stage_unique(
                self._host_ports,
                ((hp.key, hp) for hp in staged_record.host_ports),
                kind="host_port",
            )
            staged_contracts = _stage_unique(
                self._contracts,
                ((c.key, c) for c in staged_record.contracts),
                kind="contract",
            )
            staged_adapters = _stage_unique(
                self._adapters,
                ((a.key, a) for a in staged_record.adapters),
                kind="contract_adapter",
            )
            staged_resources = _stage_unique(
                self._resources,
                ((r.key, r) for r in staged_record.resources),
                kind="resource",
            )
            staged_operations = _stage_unique(
                self._operations,
                ((o.key, o) for o in staged_record.operations),
                kind="operation",
            )
            staged_coordinators = _stage_unique(
                self._coordinators,
                ((c.key, c) for c in staged_record.coordinators),
                kind="coordinator",
            )
            staged_presets = [p.model_copy(deep=True) for p in staged_record.policy_presets]

            # Atomic commit once all staging checks succeed.
            self._plugins[staged_record.key] = staged_record
            self._ports.update(staged_ports)
            self._host_ports.update(staged_host_ports)
            self._contracts.update(staged_contracts)
            self._adapters.update(staged_adapters)
            self._resources.update(staged_resources)
            self._operations.update(staged_operations)
            self._coordinators.update(staged_coordinators)
            self._policy_presets.extend(staged_presets)

            if bindings is not None:
                self._runtime_ports.update(bindings.ports)
                self._runtime_host_ports.update(bindings.host_ports)
                self._runtime_contracts.update(bindings.contracts)
                self._runtime_resources.update(bindings.resources)
                self._runtime_operations.update(bindings.operations)
                self._runtime_coordinators.update(bindings.coordinators)
                self._runtime_config_models.update(bindings.config_models)

            return staged_record.model_copy(deep=True)

    def validate(self) -> None:
        """Verify all cross-references and acyclicity across registered plugins."""
        with self._lock:
            # Pass 1: verify all direct extends / refines targets exist before cycle traversal.
            for port_key, port_desc in self._ports.items():
                for base_key in port_desc.metadata.extends:
                    if base_key not in self._ports:
                        raise UnknownDescriptorError(
                            f"Port {port_key!r} extends unknown port {base_key!r}"
                        )
            for port_key in self._ports:
                self._assert_port_acyclic(port_key)

            for contract_key, contract_desc in self._contracts.items():
                parent_key = contract_desc.metadata.refines
                if parent_key is not None and parent_key not in self._contracts:
                    raise UnknownDescriptorError(
                        f"Contract {contract_key!r} refines unknown contract {parent_key!r}"
                    )
            for contract_key in self._contracts:
                self._assert_contract_acyclic(contract_key)

            for adapter in self._adapters.values():
                if adapter.source_contract not in self._contracts:
                    raise UnknownDescriptorError(
                        f"ContractAdapter {adapter.key!r} references unknown source "
                        f"{adapter.source_contract!r}"
                    )
                if adapter.target_contract not in self._contracts:
                    raise UnknownDescriptorError(
                        f"ContractAdapter {adapter.key!r} references unknown target "
                        f"{adapter.target_contract!r}"
                    )

            for res in self._resources.values():
                for port_key in res.provides:
                    if port_key not in self._ports:
                        raise UnknownDescriptorError(
                            f"Resource {res.key!r} provides unknown port {port_key!r}"
                        )
                for hp_key in res.host_ports:
                    if hp_key not in self._host_ports:
                        raise UnknownDescriptorError(
                            f"Resource {res.key!r} declares unknown host_port {hp_key!r}"
                        )
                for ref_field in res.ref_fields:
                    if ref_field.port_key not in self._ports:
                        raise UnknownDescriptorError(
                            f"Resource {res.key!r} field {ref_field.path!r} references unknown "
                            f"port {ref_field.port_key!r}"
                        )

            for op in self._operations.values():
                for contract_key in op.implements:
                    if contract_key not in self._contracts:
                        raise UnknownDescriptorError(
                            f"Operation {op.key!r} implements unknown contract {contract_key!r}"
                        )
                for hp_key in op.host_ports:
                    if hp_key not in self._host_ports:
                        raise UnknownDescriptorError(
                            f"Operation {op.key!r} declares unknown host_port {hp_key!r}"
                        )
                for rule in op.shape_rules:
                    for hp_key in rule.require_host_ports:
                        if hp_key not in self._host_ports:
                            raise UnknownDescriptorError(
                                f"Operation {op.key!r} ShapeRule requires unknown host_port "
                                f"{hp_key!r}"
                            )
                    for slot_contract in rule.require_slots.values():
                        if slot_contract not in self._contracts:
                            raise UnknownDescriptorError(
                                f"Operation {op.key!r} ShapeRule requires unknown contract "
                                f"{slot_contract!r}"
                            )
                for ref_field in op.ref_fields:
                    if ref_field.port_key not in self._ports:
                        raise UnknownDescriptorError(
                            f"Operation {op.key!r} field {ref_field.path!r} references unknown "
                            f"port {ref_field.port_key!r}"
                        )

            for coord in self._coordinators.values():
                if coord.implements not in self._contracts:
                    raise UnknownDescriptorError(
                        f"Coordinator {coord.key!r} implements unknown contract "
                        f"{coord.implements!r}"
                    )
                for slot_field in coord.slot_fields:
                    if slot_field.contract_key not in self._contracts:
                        raise UnknownDescriptorError(
                            f"Coordinator {coord.key!r} field {slot_field.path!r} references "
                            f"unknown contract {slot_field.contract_key!r}"
                        )

    def _assert_port_acyclic(self, start_key: str) -> None:
        visiting: set[str] = set()
        visited: set[str] = set()

        def dfs(key: str) -> None:
            if key in visiting:
                raise ContractCompatibilityError(f"Cyclic @port extends= hierarchy at {key!r}")
            if key in visited:
                return
            visiting.add(key)
            for base in self._ports[key].metadata.extends:
                dfs(base)
            visiting.remove(key)
            visited.add(key)

        dfs(start_key)

    def _assert_contract_acyclic(self, start_key: str) -> None:
        seen: set[str] = set()
        current: str | None = start_key
        while current is not None:
            if current in seen:
                raise ContractCompatibilityError(
                    f"Cyclic @contract refines= hierarchy at {current!r}"
                )
            seen.add(current)
            current = self._contracts[current].metadata.refines

    # --- Direct lookups (all return deep copies to prevent post-verification mutation) ---

    def plugin(self, key: str) -> InstalledPluginRecord:
        with self._lock:
            if key not in self._plugins:
                raise UnknownDescriptorError(f"Unknown plugin {key!r}")
            return self._plugins[key].model_copy(deep=True)

    def plugins(self) -> tuple[InstalledPluginRecord, ...]:
        with self._lock:
            return tuple(p.model_copy(deep=True) for p in self._plugins.values())

    def port(self, key: str) -> PortDescriptor:
        with self._lock:
            if key not in self._ports:
                raise UnknownDescriptorError(f"Unknown port {key!r}")
            return self._ports[key].model_copy(deep=True)

    def ports(self) -> tuple[PortDescriptor, ...]:
        with self._lock:
            return tuple(p.model_copy(deep=True) for p in self._ports.values())

    def host_port(self, key: str) -> HostPortDescriptor:
        with self._lock:
            if key not in self._host_ports:
                raise UnknownDescriptorError(f"Unknown host_port {key!r}")
            return self._host_ports[key].model_copy(deep=True)

    def host_ports(self) -> tuple[HostPortDescriptor, ...]:
        with self._lock:
            return tuple(hp.model_copy(deep=True) for hp in self._host_ports.values())

    def contract(self, key: str) -> ContractDescriptor:
        with self._lock:
            if key not in self._contracts:
                raise UnknownDescriptorError(f"Unknown contract {key!r}")
            return self._contracts[key].model_copy(deep=True)

    def contracts(self) -> tuple[ContractDescriptor, ...]:
        with self._lock:
            return tuple(c.model_copy(deep=True) for c in self._contracts.values())

    def adapter(self, key: str) -> ContractAdapter:
        with self._lock:
            if key not in self._adapters:
                raise UnknownDescriptorError(f"Unknown contract_adapter {key!r}")
            return self._adapters[key].model_copy(deep=True)

    def adapters(self) -> tuple[ContractAdapter, ...]:
        with self._lock:
            return tuple(a.model_copy(deep=True) for a in self._adapters.values())

    def resource(self, key: str) -> ResourceDescriptor:
        with self._lock:
            if key not in self._resources:
                raise UnknownDescriptorError(f"Unknown resource {key!r}")
            return self._resources[key].model_copy(deep=True)

    def resources(self) -> tuple[ResourceDescriptor, ...]:
        with self._lock:
            return tuple(r.model_copy(deep=True) for r in self._resources.values())

    def operation(self, key: str) -> OperationDescriptor:
        with self._lock:
            if key not in self._operations:
                raise UnknownDescriptorError(f"Unknown operation {key!r}")
            return self._operations[key].model_copy(deep=True)

    def operations(self) -> tuple[OperationDescriptor, ...]:
        with self._lock:
            return tuple(o.model_copy(deep=True) for o in self._operations.values())

    def coordinator(self, key: str) -> CoordinatorDescriptor:
        with self._lock:
            if key not in self._coordinators:
                raise UnknownDescriptorError(f"Unknown coordinator {key!r}")
            return self._coordinators[key].model_copy(deep=True)

    def coordinators(self) -> tuple[CoordinatorDescriptor, ...]:
        with self._lock:
            return tuple(c.model_copy(deep=True) for c in self._coordinators.values())

    def policy_presets(self) -> tuple[PolicyPreset, ...]:
        with self._lock:
            return tuple(p.model_copy(deep=True) for p in self._policy_presets)

    # --- Nominal compatibility & discovery ---

    def port_satisfies(self, provided_key: str, required_key: str) -> bool:
        with self._lock:
            if provided_key not in self._ports:
                raise UnknownDescriptorError(f"Unknown port {provided_key!r}")
            if required_key not in self._ports:
                raise UnknownDescriptorError(f"Unknown port {required_key!r}")
            visited: set[str] = set()
            stack: list[str] = [provided_key]
            while stack:
                current = stack.pop()
                if current == required_key:
                    return True
                if current in visited:
                    continue
                visited.add(current)
                stack.extend(self._ports[current].metadata.extends)
            return False

    def contract_satisfies(self, provided_key: str, required_key: str) -> bool:
        with self._lock:
            if provided_key not in self._contracts:
                raise UnknownDescriptorError(f"Unknown contract {provided_key!r}")
            if required_key not in self._contracts:
                raise UnknownDescriptorError(f"Unknown contract {required_key!r}")
            visited: set[str] = set()
            current: str | None = provided_key
            while current is not None:
                if current == required_key:
                    return True
                if current in visited:
                    break
                visited.add(current)
                current = self._contracts[current].metadata.refines
            return False

    def find_adapter(self, source_contract: str, target_contract: str) -> ContractAdapter | None:
        with self._lock:
            if source_contract not in self._contracts:
                raise UnknownDescriptorError(f"Unknown contract {source_contract!r}")
            if target_contract not in self._contracts:
                raise UnknownDescriptorError(f"Unknown contract {target_contract!r}")
            for adapter in self._adapters.values():
                if (
                    adapter.source_contract == source_contract
                    and adapter.target_contract == target_contract
                ):
                    return adapter.model_copy(deep=True)
            for adapter in self._adapters.values():
                if self.contract_satisfies(
                    source_contract, adapter.source_contract
                ) and self.contract_satisfies(adapter.target_contract, target_contract):
                    return adapter.model_copy(deep=True)
            return None

    def resources_providing(self, port_key: str) -> tuple[ResourceDescriptor, ...]:
        """Return all Resources providing ``port_key`` (directly or via @port extends=)."""
        with self._lock:
            if port_key not in self._ports:
                raise UnknownDescriptorError(f"Unknown port {port_key!r}")
            return tuple(
                res.model_copy(deep=True)
                for res in self._resources.values()
                if any(self.port_satisfies(provided, port_key) for provided in res.provides)
            )

    def _matches_slot_requires(
        self,
        descriptor: OperationDescriptor | CoordinatorDescriptor,
        contract_key: str,
        requires: SlotRequires | None,
    ) -> bool:
        if requires is None:
            return True
        contract_meta = self._contracts[contract_key].metadata
        if requires.required_families and contract_meta.family not in requires.required_families:
            return False
        if requires.requires_stream and contract_meta.event_schema is None:
            return False
        if requires.stream_deliveries:
            available = set(contract_meta.stream_delivery.values())
            if not set(requires.stream_deliveries).issubset(available):
                return False
        if requires.tags and not set(requires.tags).issubset(set(descriptor.tags)):
            return False
        if isinstance(descriptor, OperationDescriptor):
            if requires.effects_in is not None and descriptor.effects not in requires.effects_in:
                return False
            if (
                requires.mediation_in is not None
                and descriptor.mediation not in requires.mediation_in
            ):
                return False
        else:
            # Programs do not declare Operation-level effects or mediation; fail closed.
            if requires.effects_in is not None or requires.mediation_in is not None:
                return False
        return True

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
                if self.contract_satisfies(implemented_key, contract_key):
                    return True
                return (
                    include_adapted and self.find_adapter(implemented_key, contract_key) is not None
                )

            matches: list[OperationDescriptor | CoordinatorDescriptor] = []
            if kind in ("any", "operation"):
                for op in self._operations.values():
                    for impl_key in op.implements:
                        if _satisfies_target(impl_key) and self._matches_slot_requires(
                            op, impl_key, requires
                        ):
                            matches.append(op.model_copy(deep=True))
                            break
            if kind in ("any", "program"):
                for coord in self._coordinators.values():
                    if _satisfies_target(coord.implements) and self._matches_slot_requires(
                        coord, coord.implements, requires
                    ):
                        matches.append(coord.model_copy(deep=True))
            return tuple(matches)

    def evaluate_shape(
        self,
        operation_key: str,
        config: Mapping[str, JsonValue],
    ) -> EffectiveShape:
        with self._lock:
            op = self.operation(operation_key)
            return self._shape_engine.evaluate(op, config, contract_lookup=self.contract)

    # --- Tier-1 runtime binding accessors (strictly blocked for Tier-2) ---

    def runtime_port(self, key: str) -> type:
        with self._lock:
            desc = self.port(key)
            if desc.trust_tier is not TrustTier.TRUSTED_CODE or key not in self._runtime_ports:
                raise TrustTierViolationError(
                    f"Port {key!r} is Tier-2 ({desc.trust_tier.value}) and has no "
                    "Control-Plane Python runtime Protocol (S-02)"
                )
            return self._runtime_ports[key]

    def runtime_host_port(self, key: str) -> type:
        with self._lock:
            desc = self.host_port(key)
            if desc.trust_tier is not TrustTier.TRUSTED_CODE or key not in self._runtime_host_ports:
                raise TrustTierViolationError(
                    f"Host port {key!r} is Tier-2 ({desc.trust_tier.value}) and has no "
                    "Control-Plane Python runtime Protocol (S-02)"
                )
            return self._runtime_host_ports[key]

    def runtime_resource(self, key: str) -> Any:
        with self._lock:
            desc = self.resource(key)
            if desc.trust_tier is not TrustTier.TRUSTED_CODE or key not in self._runtime_resources:
                raise TrustTierViolationError(
                    f"Resource {key!r} is Tier-2 ({desc.trust_tier.value}) and has no "
                    "Control-Plane Python runtime binding (S-02)"
                )
            return self._runtime_resources[key]

    def runtime_operation(self, key: str) -> Any:
        with self._lock:
            desc = self.operation(key)
            if desc.trust_tier is not TrustTier.TRUSTED_CODE or key not in self._runtime_operations:
                raise TrustTierViolationError(
                    f"Operation {key!r} is Tier-2 ({desc.trust_tier.value}) and has no "
                    "Control-Plane Python runtime binding (S-02)"
                )
            return self._runtime_operations[key]

    def runtime_coordinator(self, key: str) -> Any:
        with self._lock:
            desc = self.coordinator(key)
            if (
                desc.trust_tier is not TrustTier.TRUSTED_CODE
                or key not in self._runtime_coordinators
            ):
                raise TrustTierViolationError(
                    f"Coordinator {key!r} is Tier-2 ({desc.trust_tier.value}) and has no "
                    "Control-Plane Python runtime binding (S-02)"
                )
            return self._runtime_coordinators[key]

    def runtime_config_model(self, role: RoleKind, key: str) -> type[BaseModel]:
        with self._lock:
            if role == "resource":
                desc: ResourceDescriptor | OperationDescriptor | CoordinatorDescriptor = (
                    self.resource(key)
                )
            elif role == "operation":
                desc = self.operation(key)
            elif role == "coordinator":
                desc = self.coordinator(key)
            else:
                raise UnknownDescriptorError(f"Unknown role {role!r}")

            binding_key = (role, key)
            if (
                desc.trust_tier is not TrustTier.TRUSTED_CODE
                or binding_key not in self._runtime_config_models
            ):
                raise TrustTierViolationError(
                    f"{role.capitalize()} {key!r} is Tier-2 ({desc.trust_tier.value}) and has no "
                    "Control-Plane Python config model (S-02)"
                )
            return self._runtime_config_models[binding_key]
