"""Nominal port/contract compatibility, adapter matching, and SlotRequires filtering."""

from collections.abc import Mapping

from lumora.catalog.descriptors import (
    ContractDescriptor,
    CoordinatorDescriptor,
    OperationDescriptor,
    PortDescriptor,
)
from lumora.catalog.errors import UnknownDescriptorError
from lumora.sdk import ContractAdapter, SlotRequires


def port_satisfies(
    ports: Mapping[str, PortDescriptor],
    provided_key: str,
    required_key: str,
) -> bool:
    """Return True iff ``provided_key`` satisfies ``required_key`` via nominal extends=."""
    if provided_key not in ports:
        raise UnknownDescriptorError(f"Unknown port {provided_key!r}")
    if required_key not in ports:
        raise UnknownDescriptorError(f"Unknown port {required_key!r}")
    visited: set[str] = set()
    stack = [provided_key]
    while stack:
        current = stack.pop()
        if current == required_key:
            return True
        if current not in visited:
            visited.add(current)
            stack.extend(ports[current].metadata.extends)
    return False


def contract_satisfies(
    contracts: Mapping[str, ContractDescriptor],
    provided_key: str,
    required_key: str,
) -> bool:
    """Return True iff ``provided_key`` satisfies ``required_key`` via nominal refines=."""
    if provided_key not in contracts:
        raise UnknownDescriptorError(f"Unknown contract {provided_key!r}")
    if required_key not in contracts:
        raise UnknownDescriptorError(f"Unknown contract {required_key!r}")
    visited: set[str] = set()
    current: str | None = provided_key
    while current is not None and current not in visited:
        if current == required_key:
            return True
        visited.add(current)
        current = contracts[current].metadata.refines
    return False


def find_adapter(
    contracts: Mapping[str, ContractDescriptor],
    adapters: Mapping[str, ContractAdapter],
    source_contract: str,
    target_contract: str,
) -> ContractAdapter | None:
    """Find an exact or nominal-refinement-compatible ContractAdapter (if registered)."""
    if source_contract not in contracts:
        raise UnknownDescriptorError(f"Unknown contract {source_contract!r}")
    if target_contract not in contracts:
        raise UnknownDescriptorError(f"Unknown contract {target_contract!r}")
    for adapter in adapters.values():
        if (
            adapter.source_contract == source_contract
            and adapter.target_contract == target_contract
        ):
            return adapter.model_copy(deep=True)
    for adapter in adapters.values():
        if contract_satisfies(
            contracts, source_contract, adapter.source_contract
        ) and contract_satisfies(contracts, adapter.target_contract, target_contract):
            return adapter.model_copy(deep=True)
    return None


def matches_slot_requires(
    contracts: Mapping[str, ContractDescriptor],
    descriptor: OperationDescriptor | CoordinatorDescriptor,
    contract_key: str,
    requires: SlotRequires | None,
) -> bool:
    """Check whether ``descriptor`` implementing ``contract_key`` satisfies ``SlotRequires``."""
    if requires is None:
        return True
    contract_meta = contracts[contract_key].metadata
    if requires.required_families and contract_meta.family not in requires.required_families:
        return False
    if requires.requires_stream and contract_meta.event_schema is None:
        return False
    if requires.stream_deliveries and not set(requires.stream_deliveries).issubset(
        set(contract_meta.stream_delivery.values())
    ):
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
        return True
    return requires.effects_in is None and requires.mediation_in is None
