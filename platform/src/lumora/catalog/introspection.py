"""Unified wire-path JSON-Schema introspection for Tier-1 and Tier-2 configs (K-02, K-03, K-07)."""

from collections.abc import Mapping
from typing import Any

from pydantic import BaseModel, JsonValue

from lumora.catalog.descriptors import RefFieldDescriptor, SlotFieldDescriptor
from lumora.catalog.errors import CatalogError
from lumora.sdk import (
    ManifestCoordinator,
    ManifestOperation,
    ManifestResource,
    Plugin,
    PluginManifest,
    Scope,
    SlotRequires,
    get_config_model,
    get_contract_metadata,
    get_coordinator_spec,
    get_host_port_metadata,
    get_operation_spec,
    get_port_metadata,
    get_reconcile_handler,
    get_resource_spec,
)

_UNSUPPORTED_REF_KEYWORDS = ("$dynamicRef", "$recursiveRef")
_FORBIDDEN_CONNECTOR_KEYWORDS = ("not", "contains")
_AMBIGUOUS_PROP_CHARS = (".", "[", "]", "*")


def introspect_config_model(
    config_model: type[BaseModel],
) -> tuple[dict[str, JsonValue], tuple[RefFieldDescriptor, ...], tuple[SlotFieldDescriptor, ...]]:
    """Extract canonical JSON schema, Ref[P] fields, and Slot[C] fields using wire paths."""
    schema: dict[str, JsonValue] = config_model.model_json_schema()
    refs, slots = introspect_config_schema(schema)
    return schema, refs, slots


def _resolve_local_ref(
    ref_value: str,
    defs: Mapping[str, Any],
    *,
    path: str,
) -> tuple[str, Mapping[str, Any]]:
    prefix = "#/$defs/"
    if not ref_value.startswith(prefix):
        raise CatalogError(
            f"Unsupported non-local $ref {ref_value!r} at {path!r}: "
            "connector semantics cannot be verified"
        )
    name = ref_value[len(prefix) :]
    target = defs.get(name)
    if not isinstance(target, Mapping):
        raise CatalogError(f"Unresolved $ref {ref_value!r} at {path!r}")
    return name, target


def _validate_property_segment(prop_name: str, *, path: str) -> None:
    if any(ch in prop_name for ch in _AMBIGUOUS_PROP_CHARS):
        raise CatalogError(
            f"Ambiguous property name {prop_name!r} at {path!r}: "
            "connector-bearing wire properties cannot contain '.', '[', ']', or '*'"
        )


def introspect_config_schema(
    schema: Mapping[str, JsonValue],
) -> tuple[tuple[RefFieldDescriptor, ...], tuple[SlotFieldDescriptor, ...]]:
    """Extract Ref[P] and Slot[C] descriptors from a JSON Schema (shared by Tier-1 and Tier-2)."""
    defs_raw = schema.get("$defs")
    defs: Mapping[str, Any] = defs_raw if isinstance(defs_raw, Mapping) else {}
    refs: list[RefFieldDescriptor] = []
    slots: list[SlotFieldDescriptor] = []

    def record_connector(
        node: Mapping[str, Any],
        *,
        path: str,
        segments: tuple[str, ...],
        required: bool,
        is_collection: bool,
        forbidden_context: str | None,
    ) -> None:
        ref_ext = node.get("x-lumora-ref")
        if ref_ext is not None:
            if forbidden_context is not None:
                raise CatalogError(
                    f"Connector inside unsupported JSON Schema keyword "
                    f"{forbidden_context!r} at {path!r}"
                )
            if not isinstance(ref_ext, Mapping):
                raise CatalogError(f"Malformed x-lumora-ref at {path!r}")
            port_key = ref_ext.get("port")
            scope_raw = ref_ext.get("scope", Scope.ATTEMPT_SHARED.value)
            if not isinstance(port_key, str):
                raise CatalogError(f"Malformed x-lumora-ref at {path!r}: missing 'port'")
            try:
                scope = Scope(str(scope_raw))
            except ValueError as exc:
                raise CatalogError(f"Invalid x-lumora-ref scope {scope_raw!r} at {path!r}") from exc
            refs.append(
                RefFieldDescriptor(
                    path=path,
                    port_key=port_key,
                    scope=scope,
                    required=required,
                    is_collection=is_collection,
                    segments=segments,
                )
            )

        slot_ext = node.get("x-lumora-slot")
        if slot_ext is not None:
            if forbidden_context is not None:
                raise CatalogError(
                    f"Connector inside unsupported JSON Schema keyword "
                    f"{forbidden_context!r} at {path!r}"
                )
            if not isinstance(slot_ext, Mapping):
                raise CatalogError(f"Malformed x-lumora-slot at {path!r}")
            contract_key = slot_ext.get("contract")
            kind = slot_ext.get("kind", "any")
            if not isinstance(contract_key, str):
                raise CatalogError(f"Malformed x-lumora-slot at {path!r}: missing 'contract'")
            if kind not in ("any", "program"):
                raise CatalogError(f"Invalid x-lumora-slot kind {kind!r} at {path!r}")
            requires_raw = slot_ext.get("requires")
            if requires_raw is not None:
                if not isinstance(requires_raw, Mapping):
                    raise CatalogError(f"Malformed x-lumora-slot requires at {path!r}")
                try:
                    requires = SlotRequires.from_json_dict(dict(requires_raw))
                except ValueError as exc:
                    raise CatalogError(
                        f"Invalid x-lumora-slot requires at {path!r}: {exc}"
                    ) from exc
            else:
                requires = None
            slots.append(
                SlotFieldDescriptor(
                    path=path,
                    contract_key=contract_key,
                    program_only=(kind == "program"),
                    requires=requires,
                    required=required,
                    is_collection=is_collection,
                    segments=segments,
                )
            )

    def walk(
        node: Mapping[str, Any],
        *,
        path: str,
        segments: tuple[str, ...],
        required: bool,
        is_collection: bool,
        seen_refs: frozenset[str],
        forbidden_context: str | None = None,
    ) -> None:
        # Fail closed on dynamic/recursive refs at every schema node (including not/contains).
        for bad_ref_kw in _UNSUPPORTED_REF_KEYWORDS:
            if bad_ref_kw in node:
                raise CatalogError(
                    f"Unsupported JSON Schema keyword {bad_ref_kw!r} at {path!r}: "
                    "connector semantics cannot be verified"
                )

        # Record connector extensions declared directly on this schema node.
        record_connector(
            node,
            path=path,
            segments=segments,
            required=required,
            is_collection=is_collection,
            forbidden_context=forbidden_context,
        )

        # Always inspect $ref targets too (even if `node` had its own connector extension),
        # so an adversary cannot hide a forbidden connector inside a referenced sub-schema.
        ref_val = node.get("$ref")
        if isinstance(ref_val, str):
            ref_name, target = _resolve_local_ref(ref_val, defs, path=path)
            if ref_name not in seen_refs:
                walk(
                    target,
                    path=path,
                    segments=segments,
                    required=required,
                    is_collection=is_collection,
                    seen_refs=seen_refs | {ref_name},
                    forbidden_context=forbidden_context,
                )

        # Walk negated/existential sub-schemas using the same schema-aware walker with
        # forbidden_context set so connectors (direct or via $ref) and unsupported refs fail closed.
        for forbidden_kw in _FORBIDDEN_CONNECTOR_KEYWORDS:
            sub = node.get(forbidden_kw)
            if isinstance(sub, Mapping):
                walk(
                    sub,
                    path=path,
                    segments=segments,
                    required=False,
                    is_collection=is_collection,
                    seen_refs=seen_refs,
                    forbidden_context=forbidden_context or forbidden_kw,
                )

        properties = node.get("properties")
        if isinstance(properties, Mapping):
            req_list = node.get("required")
            req_set = set(req_list) if isinstance(req_list, list) else set()
            for prop_name, prop_schema in properties.items():
                if isinstance(prop_schema, Mapping):
                    prop_str = str(prop_name)
                    next_path = f"{path}.{prop_str}" if path else prop_str
                    before_count = len(refs) + len(slots)
                    walk(
                        prop_schema,
                        path=next_path,
                        segments=(*segments, prop_str),
                        required=required and (prop_name in req_set),
                        is_collection=is_collection,
                        seen_refs=seen_refs,
                        forbidden_context=forbidden_context,
                    )
                    if len(refs) + len(slots) > before_count:
                        _validate_property_segment(prop_str, path=path)

        pattern_props = node.get("patternProperties")
        if isinstance(pattern_props, Mapping):
            for prop_schema in pattern_props.values():
                if isinstance(prop_schema, Mapping):
                    walk(
                        prop_schema,
                        path=f"{path}.*" if path else "*",
                        segments=(*segments, "*"),
                        required=False,
                        is_collection=True,
                        seen_refs=seen_refs,
                        forbidden_context=forbidden_context,
                    )

        prefix_items = node.get("prefixItems")
        if isinstance(prefix_items, list):
            for idx, item_schema in enumerate(prefix_items):
                if isinstance(item_schema, Mapping):
                    walk(
                        item_schema,
                        path=f"{path}[{idx}]" if path else f"[{idx}]",
                        segments=(*segments, f"[{idx}]"),
                        required=required,
                        is_collection=True,
                        seen_refs=seen_refs,
                        forbidden_context=forbidden_context,
                    )

        items = node.get("items")
        if isinstance(items, Mapping):
            walk(
                items,
                path=f"{path}[]" if path else "[]",
                segments=(*segments, "[]"),
                required=required,
                is_collection=True,
                seen_refs=seen_refs,
                forbidden_context=forbidden_context,
            )
        elif isinstance(items, list):
            for idx, item_schema in enumerate(items):
                if isinstance(item_schema, Mapping):
                    walk(
                        item_schema,
                        path=f"{path}[{idx}]" if path else f"[{idx}]",
                        segments=(*segments, f"[{idx}]"),
                        required=required,
                        is_collection=True,
                        seen_refs=seen_refs,
                        forbidden_context=forbidden_context,
                    )

        for map_kw in ("additionalProperties", "unevaluatedProperties"):
            sub_map = node.get(map_kw)
            if isinstance(sub_map, Mapping):
                walk(
                    sub_map,
                    path=f"{path}.*" if path else "*",
                    segments=(*segments, "*"),
                    required=required if map_kw == "additionalProperties" else False,
                    is_collection=True,
                    seen_refs=seen_refs,
                    forbidden_context=forbidden_context,
                )

        uneval_items = node.get("unevaluatedItems")
        if isinstance(uneval_items, Mapping):
            walk(
                uneval_items,
                path=f"{path}[]" if path else "[]",
                segments=(*segments, "[]"),
                required=False,
                is_collection=True,
                seen_refs=seen_refs,
                forbidden_context=forbidden_context,
            )

        for dep_kw in ("dependentSchemas", "dependencies"):
            dependent = node.get(dep_kw)
            if isinstance(dependent, Mapping):
                for dep_schema in dependent.values():
                    if isinstance(dep_schema, Mapping):
                        walk(
                            dep_schema,
                            path=path,
                            segments=segments,
                            required=False,
                            is_collection=is_collection,
                            seen_refs=seen_refs,
                            forbidden_context=forbidden_context,
                        )

        for cond_kw in ("if", "then", "else"):
            sub_schema = node.get(cond_kw)
            if isinstance(sub_schema, Mapping):
                walk(
                    sub_schema,
                    path=path,
                    segments=segments,
                    required=False,
                    is_collection=is_collection,
                    seen_refs=seen_refs,
                    forbidden_context=forbidden_context,
                )

        for branch_key in ("anyOf", "oneOf", "allOf"):
            branches = node.get(branch_key)
            if isinstance(branches, list):
                nullable = any(
                    isinstance(item, Mapping) and item.get("type") == "null" for item in branches
                )
                branch_required = required and not nullable and branch_key == "allOf"
                if branch_key in ("anyOf", "oneOf"):
                    non_null = [
                        item
                        for item in branches
                        if isinstance(item, Mapping) and item.get("type") != "null"
                    ]
                    branch_required = required and not nullable and len(non_null) == 1
                for item in branches:
                    if isinstance(item, Mapping):
                        walk(
                            item,
                            path=path,
                            segments=segments,
                            required=branch_required and item.get("type") != "null",
                            is_collection=is_collection,
                            seen_refs=seen_refs,
                            forbidden_context=forbidden_context,
                        )

    walk(schema, path="", segments=(), required=True, is_collection=False, seen_refs=frozenset())
    return tuple(refs), tuple(slots)


def plugin_to_manifest(plugin: Plugin) -> PluginManifest:
    """Export a Tier-1 Python Plugin into a pure-JSON PluginManifest."""
    manifest_resources: list[ManifestResource] = []
    for res in plugin.resources:
        res_spec = get_resource_spec(res)
        schema, _, _ = introspect_config_model(get_config_model(res))
        manifest_resources.append(
            ManifestResource(
                key=res_spec.key,
                provides=res_spec.provides,
                config_schema=schema,
                supports_probe=res_spec.supports_probe,
                title=res_spec.title,
                description=res_spec.description,
            )
        )

    manifest_operations: list[ManifestOperation] = []
    for op in plugin.operations:
        op_spec = get_operation_spec(op)
        schema, _, _ = introspect_config_model(get_config_model(op))
        manifest_operations.append(
            ManifestOperation(
                key=op_spec.key,
                implements=op_spec.implements,
                config_schema=schema,
                effects=op_spec.effects,
                mediation=op_spec.mediation,
                host_ports=op_spec.host_ports,
                shape_rules=op_spec.shape_rules,
                supports_reconcile=get_reconcile_handler(op) is not None,
                tags=op_spec.tags,
                title=op_spec.title,
                description=op_spec.description,
            )
        )

    manifest_coordinators: list[ManifestCoordinator] = []
    for coord in plugin.coordinators:
        coord_spec = get_coordinator_spec(coord)
        schema, _, _ = introspect_config_model(get_config_model(coord))
        manifest_coordinators.append(
            ManifestCoordinator(
                key=coord_spec.key,
                implements=coord_spec.implements,
                config_schema=schema,
                tags=coord_spec.tags,
                title=coord_spec.title,
                description=coord_spec.description,
            )
        )

    return PluginManifest(
        key=plugin.key,
        version=plugin.version,
        trust_tier=plugin.trust_tier,
        signature=None,
        ports=tuple(get_port_metadata(p) for p in plugin.ports),
        host_ports=tuple(get_host_port_metadata(hp) for hp in plugin.host_ports),
        contracts=tuple(get_contract_metadata(c) for c in plugin.contracts),
        adapters=plugin.adapters,
        resources=tuple(manifest_resources),
        operations=tuple(manifest_operations),
        coordinators=tuple(manifest_coordinators),
        policy_presets=plugin.policy_presets,
    )
