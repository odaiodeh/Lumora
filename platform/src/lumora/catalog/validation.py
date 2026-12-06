"""Cross-reference and acyclicity validation over registered Catalog descriptors (DP2)."""

from collections.abc import Mapping

from lumora.catalog.descriptors import (
    ContractDescriptor,
    CoordinatorDescriptor,
    HostPortDescriptor,
    OperationDescriptor,
    PortDescriptor,
    ResourceDescriptor,
)
from lumora.catalog.errors import ContractCompatibilityError, UnknownDescriptorError
from lumora.sdk import ContractAdapter


def _assert_port_acyclic(ports: Mapping[str, PortDescriptor], start_key: str) -> None:
    visiting: set[str] = set()
    visited: set[str] = set()

    def dfs(key: str) -> None:
        if key in visiting:
            raise ContractCompatibilityError(f"Cyclic @port extends= hierarchy at {key!r}")
        if key in visited:
            return
        visiting.add(key)
        for base in ports[key].metadata.extends:
            dfs(base)
        visiting.remove(key)
        visited.add(key)

    dfs(start_key)


def _assert_contract_acyclic(contracts: Mapping[str, ContractDescriptor], start_key: str) -> None:
    seen: set[str] = set()
    current: str | None = start_key
    while current is not None:
        if current in seen:
            raise ContractCompatibilityError(f"Cyclic @contract refines= hierarchy at {current!r}")
        seen.add(current)
        current = contracts[current].metadata.refines


def _validate_interfaces(
    ports: Mapping[str, PortDescriptor],
    contracts: Mapping[str, ContractDescriptor],
    adapters: Mapping[str, ContractAdapter],
) -> None:
    for port_key, port_desc in ports.items():
        for base_key in port_desc.metadata.extends:
            if base_key not in ports:
                raise UnknownDescriptorError(f"Port {port_key!r} extends unknown port {base_key!r}")
    for port_key in ports:
        _assert_port_acyclic(ports, port_key)

    for contract_key, contract_desc in contracts.items():
        parent_key = contract_desc.metadata.refines
        if parent_key is not None and parent_key not in contracts:
            raise UnknownDescriptorError(
                f"Contract {contract_key!r} refines unknown contract {parent_key!r}"
            )
    for contract_key in contracts:
        _assert_contract_acyclic(contracts, contract_key)

    for adapter in adapters.values():
        if adapter.source_contract not in contracts:
            raise UnknownDescriptorError(
                f"ContractAdapter {adapter.key!r} references unknown source "
                f"{adapter.source_contract!r}"
            )
        if adapter.target_contract not in contracts:
            raise UnknownDescriptorError(
                f"ContractAdapter {adapter.key!r} references unknown target "
                f"{adapter.target_contract!r}"
            )


def _validate_resources(
    resources: Mapping[str, ResourceDescriptor],
    ports: Mapping[str, PortDescriptor],
    host_ports: Mapping[str, HostPortDescriptor],
) -> None:
    for res in resources.values():
        for port_key in res.provides:
            if port_key not in ports:
                raise UnknownDescriptorError(
                    f"Resource {res.key!r} provides unknown port {port_key!r}"
                )
        for hp_key in res.host_ports:
            if hp_key not in host_ports:
                raise UnknownDescriptorError(
                    f"Resource {res.key!r} declares unknown host_port {hp_key!r}"
                )
        for ref_field in res.ref_fields:
            if ref_field.port_key not in ports:
                raise UnknownDescriptorError(
                    f"Resource {res.key!r} field {ref_field.path!r} references unknown "
                    f"port {ref_field.port_key!r}"
                )


def _validate_operations(
    operations: Mapping[str, OperationDescriptor],
    ports: Mapping[str, PortDescriptor],
    host_ports: Mapping[str, HostPortDescriptor],
    contracts: Mapping[str, ContractDescriptor],
) -> None:
    for op in operations.values():
        for contract_key in op.implements:
            if contract_key not in contracts:
                raise UnknownDescriptorError(
                    f"Operation {op.key!r} implements unknown contract {contract_key!r}"
                )
        for hp_key in op.host_ports:
            if hp_key not in host_ports:
                raise UnknownDescriptorError(
                    f"Operation {op.key!r} declares unknown host_port {hp_key!r}"
                )
        for rule in op.shape_rules:
            for hp_key in rule.require_host_ports:
                if hp_key not in host_ports:
                    raise UnknownDescriptorError(
                        f"Operation {op.key!r} ShapeRule requires unknown host_port {hp_key!r}"
                    )
            for slot_contract in rule.require_slots.values():
                if slot_contract not in contracts:
                    raise UnknownDescriptorError(
                        f"Operation {op.key!r} ShapeRule requires unknown contract "
                        f"{slot_contract!r}"
                    )
        for ref_field in op.ref_fields:
            if ref_field.port_key not in ports:
                raise UnknownDescriptorError(
                    f"Operation {op.key!r} field {ref_field.path!r} references unknown "
                    f"port {ref_field.port_key!r}"
                )


def _validate_coordinators(
    coordinators: Mapping[str, CoordinatorDescriptor],
    contracts: Mapping[str, ContractDescriptor],
) -> None:
    for coord in coordinators.values():
        if coord.implements not in contracts:
            raise UnknownDescriptorError(
                f"Coordinator {coord.key!r} implements unknown contract {coord.implements!r}"
            )
        for slot_field in coord.slot_fields:
            if slot_field.contract_key not in contracts:
                raise UnknownDescriptorError(
                    f"Coordinator {coord.key!r} field {slot_field.path!r} references "
                    f"unknown contract {slot_field.contract_key!r}"
                )


def validate_catalog_graph(
    *,
    ports: Mapping[str, PortDescriptor],
    host_ports: Mapping[str, HostPortDescriptor],
    contracts: Mapping[str, ContractDescriptor],
    adapters: Mapping[str, ContractAdapter],
    resources: Mapping[str, ResourceDescriptor],
    operations: Mapping[str, OperationDescriptor],
    coordinators: Mapping[str, CoordinatorDescriptor],
) -> None:
    """Verify every cross-reference and @port/@contract acyclicity across the catalog."""
    _validate_interfaces(ports, contracts, adapters)
    _validate_resources(resources, ports, host_ports)
    _validate_operations(operations, ports, host_ports, contracts)
    _validate_coordinators(coordinators, contracts)
