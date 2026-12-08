"""Resource closure collector and SlotRequires checker for RevisionManifest publication."""

from collections.abc import Mapping
from dataclasses import dataclass, field
from uuid import UUID

from jsonschema import Draft202012Validator
from jsonschema import ValidationError as JsonSchemaValidationError
from pydantic import JsonValue, ValidationError
from referencing import Registry

from lumora.catalog import Catalog, OperationDescriptor
from lumora.catalog.compatibility import matches_slot_requires
from lumora.operations import ExecutionPlacement, MediationGate
from lumora.programs.call_support import JSON_CONTRACT_KEY
from lumora.programs.errors import (
    ProgramAccessError,
    ProgramValidationError,
    format_validation_error,
)
from lumora.programs.revisions.environments import (
    ProfileCatalogPort,
    resolve_operation_publish_placement,
)
from lumora.programs.revisions.manifest import (
    PinnedOperationBinding,
    PinnedProgramBinding,
    PinnedResourceRef,
)
from lumora.resources.refs import extract_ref_edges
from lumora.resources.store import ResourceStore
from lumora.sdk import NamedEnvironmentSpec, OperationBinding, SlotRequires, TrustTier


@dataclass
class PublishCollector:
    """Mutable accumulator for non-secret pins collected during Program publication."""

    op_bindings: list[PinnedOperationBinding] = field(default_factory=list)
    prog_bindings: list[PinnedProgramBinding] = field(default_factory=list)
    resources: dict[UUID, PinnedResourceRef] = field(default_factory=dict)


def validate_operation_config(
    catalog: Catalog,
    desc: OperationDescriptor,
    raw_config: Mapping[str, JsonValue],
    *,
    slot_path: str,
) -> dict[str, JsonValue]:
    """Validate operation config for both Tier-1 Python models and Tier-2 JSON Schemas."""
    if desc.trust_tier is TrustTier.TRUSTED_CODE:
        op_cfg_model = catalog.runtime_config_model("operation", desc.key)
        try:
            return op_cfg_model.model_validate(raw_config).model_dump(mode="json")
        except ValidationError as exc:
            raise ProgramValidationError(
                f"Invalid config for operation {desc.key!r} at {slot_path!r}: "
                f"{format_validation_error(exc)}"
            ) from None
    cfg_dict = dict(raw_config)
    try:
        Draft202012Validator(desc.config_schema, registry=Registry()).validate(cfg_dict)
    except JsonSchemaValidationError as exc:
        loc = ".".join(str(p) for p in exc.absolute_path) or "<root>"
        raise ProgramValidationError(
            f"Invalid Tier-2 config for operation {desc.key!r} at {slot_path!r} ({loc}): "
            f"{exc.message}"
        ) from None
    return cfg_dict


def resolve_slot_adapter_key(
    catalog: Catalog,
    *,
    target_contract: str,
    required_contract: str | None,
    label: str,
) -> str | None:
    """Validate contract compatibility and return the ContractAdapter key if needed."""
    if required_contract is None or required_contract == JSON_CONTRACT_KEY:
        return None
    if catalog.contract_satisfies(target_contract, required_contract):
        return None
    adapter = catalog.find_adapter(target_contract, required_contract)
    if adapter is None:
        raise ProgramValidationError(
            f"{label} contract {target_contract!r} does not satisfy slot contract "
            f"{required_contract!r}"
        )
    return adapter.key


def assert_slot_requires(
    catalog: Catalog,
    descriptor: object,
    *,
    effective_contract: str,
    requires: SlotRequires | None,
    slot_path: str,
    target_key: str,
) -> None:
    """Enforce SlotRequires metadata fail-closed at Publish time (K-07)."""
    if requires is None:
        return
    contracts_map = {c.key: c for c in catalog.contracts()}
    if not matches_slot_requires(contracts_map, descriptor, effective_contract, requires):  # type: ignore[arg-type]
        raise ProgramValidationError(
            f"Binding {target_key!r} at {slot_path!r} violates SlotRequires constraints"
        )


async def collect_resource_closure(
    catalog: Catalog,
    resource_store: ResourceStore,
    resource_ids: list[tuple[UUID, str]],
    *,
    owner_id: str,
    collector: PublishCollector,
    visited: set[UUID],
) -> None:
    """Walk transitive Resource dependencies enforcing owner isolation and port compatibility."""
    for res_id, req_port in resource_ids:
        rec = await resource_store.get(res_id)
        if rec is None:
            raise ProgramValidationError(f"Referenced Resource {res_id} not found")
        if rec.owner_id != owner_id:
            raise ProgramAccessError(f"Referenced Resource {res_id} belongs to another owner")
        desc = catalog.resource(rec.type_key)
        if not any(catalog.port_satisfies(p, req_port) for p in desc.provides):
            raise ProgramValidationError(
                f"Resource {res_id} ({rec.type_key}) does not satisfy port {req_port!r}"
            )
        collector.resources[res_id] = PinnedResourceRef(
            resource_id=rec.resource_id,
            type_key=rec.type_key,
            version=rec.version,
            provides=desc.provides,
        )
        if res_id in visited:
            continue
        visited.add(res_id)
        edges = extract_ref_edges(rec.config, desc.ref_fields)
        await collect_resource_closure(
            catalog,
            resource_store,
            [(e.target_id, e.required_port) for e in edges],
            owner_id=owner_id,
            collector=collector,
            visited=visited,
        )


async def pin_operation_binding(
    *,
    catalog: Catalog,
    resource_store: ResourceStore,
    mediation_gate: MediationGate,
    profile_catalog: ProfileCatalogPort | None,
    slot_path: str,
    binding: OperationBinding,
    required_contract: str | None,
    requires: SlotRequires | None,
    owner_id: str,
    collector: PublishCollector,
    declared_environments: Mapping[str, NamedEnvironmentSpec],
    env_placements: Mapping[str, ExecutionPlacement | None],
) -> None:
    """Validate, check placement/mediation, collect resource closure, and pin an Operation."""
    desc = catalog.operation(binding.operation_key)
    effective_cfg = validate_operation_config(
        catalog, desc, binding.config, slot_path=slot_path
    )
    shape = catalog.evaluate_shape(binding.operation_key, effective_cfg)
    placement = resolve_operation_publish_placement(
        binding,
        desc,
        slot_path=slot_path,
        owner_id=owner_id,
        declared_environments=declared_environments,
        env_placements=env_placements,
        profile_catalog=profile_catalog,
        mediation_gate=mediation_gate,
    )
    mediation_gate.check(desc, shape, placement=placement)

    adapter_key = resolve_slot_adapter_key(
        catalog,
        target_contract=shape.contract_key,
        required_contract=required_contract,
        label=f"Operation {binding.operation_key!r}",
    )
    assert_slot_requires(
        catalog,
        desc,
        effective_contract=shape.contract_key,
        requires=requires,
        slot_path=slot_path,
        target_key=binding.operation_key,
    )

    edges = extract_ref_edges(effective_cfg, desc.ref_fields)
    op_visited: set[UUID] = set()
    await collect_resource_closure(
        catalog,
        resource_store,
        [(e.target_id, e.required_port) for e in edges],
        owner_id=owner_id,
        collector=collector,
        visited=op_visited,
    )
    collector.op_bindings.append(
        PinnedOperationBinding(
            slot_path=slot_path,
            operation_key=binding.operation_key,
            effective_contract=shape.contract_key,
            input_schema=shape.input_schema,
            output_schema=shape.output_schema,
            effects=desc.effects,
            mediation=desc.mediation,
            supports_reconcile=desc.supports_reconcile,
            adapter_key=adapter_key,
            required_host_ports=shape.required_host_ports,
            placement_profile=binding.placement_profile,
            environment=binding.environment,
            resource_refs=tuple(sorted(op_visited, key=str)),
        )
    )
