"""Unified wire-path JSON-Schema introspection for Tier-1 and Tier-2 configs (K-02, K-03, K-07)."""

from collections.abc import Mapping
from dataclasses import dataclass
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


@dataclass(frozen=True)
class _WalkFrame:
    path: str
    segments: tuple[str, ...]
    required: bool
    is_collection: bool
    seen_refs: frozenset[str]
    forbidden_context: str | None = None

    def child(
        self,
        *,
        path: str | None = None,
        segments: tuple[str, ...] | None = None,
        required: bool | None = None,
        is_collection: bool | None = None,
        seen_refs: frozenset[str] | None = None,
        forbidden_context: str | None = None,
    ) -> _WalkFrame:
        return _WalkFrame(
            path=self.path if path is None else path,
            segments=self.segments if segments is None else segments,
            required=self.required if required is None else required,
            is_collection=self.is_collection if is_collection is None else is_collection,
            seen_refs=self.seen_refs if seen_refs is None else seen_refs,
            forbidden_context=(
                self.forbidden_context if forbidden_context is None else forbidden_context
            ),
        )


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


class _SchemaIntrospector:
    """Cohesive JSON Schema walker extracting Ref[P] and Slot[C] descriptors."""

    def __init__(self, schema: Mapping[str, JsonValue]) -> None:
        defs_raw = schema.get("$defs")
        self._defs: Mapping[str, Any] = defs_raw if isinstance(defs_raw, Mapping) else {}
        self.refs: list[RefFieldDescriptor] = []
        self.slots: list[SlotFieldDescriptor] = []

    def _record_ref(self, ref_ext: Any, frame: _WalkFrame) -> None:
        if frame.forbidden_context is not None:
            raise CatalogError(
                f"Connector inside unsupported JSON Schema keyword "
                f"{frame.forbidden_context!r} at {frame.path!r}"
            )
        if not isinstance(ref_ext, Mapping):
            raise CatalogError(f"Malformed x-lumora-ref at {frame.path!r}")
        port_key = ref_ext.get("port")
        scope_raw = ref_ext.get("scope", Scope.ATTEMPT_SHARED.value)
        if not isinstance(port_key, str):
            raise CatalogError(f"Malformed x-lumora-ref at {frame.path!r}: missing 'port'")
        try:
            scope = Scope(str(scope_raw))
        except ValueError as exc:
            raise CatalogError(
                f"Invalid x-lumora-ref scope {scope_raw!r} at {frame.path!r}"
            ) from exc
        self.refs.append(
            RefFieldDescriptor(
                path=frame.path,
                port_key=port_key,
                scope=scope,
                required=frame.required,
                is_collection=frame.is_collection,
                segments=frame.segments,
            )
        )

    def _record_slot(self, slot_ext: Any, frame: _WalkFrame) -> None:
        if frame.forbidden_context is not None:
            raise CatalogError(
                f"Connector inside unsupported JSON Schema keyword "
                f"{frame.forbidden_context!r} at {frame.path!r}"
            )
        if not isinstance(slot_ext, Mapping):
            raise CatalogError(f"Malformed x-lumora-slot at {frame.path!r}")
        contract_key = slot_ext.get("contract")
        kind = slot_ext.get("kind", "any")
        if not isinstance(contract_key, str):
            raise CatalogError(f"Malformed x-lumora-slot at {frame.path!r}: missing 'contract'")
        if kind not in ("any", "program"):
            raise CatalogError(f"Invalid x-lumora-slot kind {kind!r} at {frame.path!r}")
        requires_raw = slot_ext.get("requires")
        requires: SlotRequires | None = None
        if requires_raw is not None:
            if not isinstance(requires_raw, Mapping):
                raise CatalogError(f"Malformed x-lumora-slot requires at {frame.path!r}")
            try:
                requires = SlotRequires.from_json_dict(dict(requires_raw))
            except ValueError as exc:
                raise CatalogError(
                    f"Invalid x-lumora-slot requires at {frame.path!r}: {exc}"
                ) from exc
        self.slots.append(
            SlotFieldDescriptor(
                path=frame.path,
                contract_key=contract_key,
                program_only=(kind == "program"),
                requires=requires,
                required=frame.required,
                is_collection=frame.is_collection,
                segments=frame.segments,
            )
        )

    def _walk_object_children(self, node: Mapping[str, Any], frame: _WalkFrame) -> None:
        properties = node.get("properties")
        if isinstance(properties, Mapping):
            req_list = node.get("required")
            req_set = set(req_list) if isinstance(req_list, list) else set()
            for prop_name, prop_schema in properties.items():
                if not isinstance(prop_schema, Mapping):
                    continue
                prop_str = str(prop_name)
                next_path = f"{frame.path}.{prop_str}" if frame.path else prop_str
                before = len(self.refs) + len(self.slots)
                self.walk(
                    prop_schema,
                    frame.child(
                        path=next_path,
                        segments=(*frame.segments, prop_str),
                        required=frame.required and (prop_name in req_set),
                    ),
                )
                if len(self.refs) + len(self.slots) > before:
                    _validate_property_segment(prop_str, path=frame.path)

        pattern_props = node.get("patternProperties")
        if isinstance(pattern_props, Mapping):
            wildcard = frame.child(
                path=f"{frame.path}.*" if frame.path else "*",
                segments=(*frame.segments, "*"),
                required=False,
                is_collection=True,
            )
            for prop_schema in pattern_props.values():
                if isinstance(prop_schema, Mapping):
                    self.walk(prop_schema, wildcard)

        for map_kw in ("additionalProperties", "unevaluatedProperties"):
            sub_map = node.get(map_kw)
            if isinstance(sub_map, Mapping):
                self.walk(
                    sub_map,
                    frame.child(
                        path=f"{frame.path}.*" if frame.path else "*",
                        segments=(*frame.segments, "*"),
                        required=frame.required if map_kw == "additionalProperties" else False,
                        is_collection=True,
                    ),
                )

    def _walk_array_children(self, node: Mapping[str, Any], frame: _WalkFrame) -> None:
        for tuple_kw in ("prefixItems", "items"):
            seq = node.get(tuple_kw)
            if isinstance(seq, list):
                for idx, item_schema in enumerate(seq):
                    if isinstance(item_schema, Mapping):
                        self.walk(
                            item_schema,
                            frame.child(
                                path=f"{frame.path}[{idx}]" if frame.path else f"[{idx}]",
                                segments=(*frame.segments, f"[{idx}]"),
                                is_collection=True,
                            ),
                        )

        items = node.get("items")
        if isinstance(items, Mapping):
            self.walk(
                items,
                frame.child(
                    path=f"{frame.path}[]" if frame.path else "[]",
                    segments=(*frame.segments, "[]"),
                    is_collection=True,
                ),
            )

        uneval_items = node.get("unevaluatedItems")
        if isinstance(uneval_items, Mapping):
            self.walk(
                uneval_items,
                frame.child(
                    path=f"{frame.path}[]" if frame.path else "[]",
                    segments=(*frame.segments, "[]"),
                    required=False,
                    is_collection=True,
                ),
            )

    def _walk_combinators(self, node: Mapping[str, Any], frame: _WalkFrame) -> None:
        for dep_kw in ("dependentSchemas", "dependencies"):
            dependent = node.get(dep_kw)
            if isinstance(dependent, Mapping):
                for dep_schema in dependent.values():
                    if isinstance(dep_schema, Mapping):
                        self.walk(dep_schema, frame.child(required=False))

        for cond_kw in ("if", "then", "else"):
            sub_schema = node.get(cond_kw)
            if isinstance(sub_schema, Mapping):
                self.walk(sub_schema, frame.child(required=False))

        for branch_key in ("anyOf", "oneOf", "allOf"):
            branches = node.get(branch_key)
            if not isinstance(branches, list):
                continue
            nullable = any(
                isinstance(item, Mapping) and item.get("type") == "null" for item in branches
            )
            if branch_key == "allOf":
                branch_required = frame.required and not nullable
            else:
                non_null = [
                    item
                    for item in branches
                    if isinstance(item, Mapping) and item.get("type") != "null"
                ]
                branch_required = frame.required and not nullable and len(non_null) == 1
            for item in branches:
                if isinstance(item, Mapping):
                    self.walk(
                        item,
                        frame.child(required=branch_required and item.get("type") != "null"),
                    )

    def walk(self, node: Mapping[str, Any], frame: _WalkFrame) -> None:
        for bad_ref_kw in _UNSUPPORTED_REF_KEYWORDS:
            if bad_ref_kw in node:
                raise CatalogError(
                    f"Unsupported JSON Schema keyword {bad_ref_kw!r} at {frame.path!r}: "
                    "connector semantics cannot be verified"
                )
        if (ref_ext := node.get("x-lumora-ref")) is not None:
            self._record_ref(ref_ext, frame)
        if (slot_ext := node.get("x-lumora-slot")) is not None:
            self._record_slot(slot_ext, frame)

        ref_val = node.get("$ref")
        if isinstance(ref_val, str):
            ref_name, target = _resolve_local_ref(ref_val, self._defs, path=frame.path)
            if ref_name not in frame.seen_refs:
                self.walk(target, frame.child(seen_refs=frame.seen_refs | {ref_name}))

        for forbidden_kw in _FORBIDDEN_CONNECTOR_KEYWORDS:
            sub = node.get(forbidden_kw)
            if isinstance(sub, Mapping):
                self.walk(
                    sub,
                    frame.child(
                        required=False,
                        forbidden_context=frame.forbidden_context or forbidden_kw,
                    ),
                )

        self._walk_object_children(node, frame)
        self._walk_array_children(node, frame)
        self._walk_combinators(node, frame)


def introspect_config_model(
    config_model: type[BaseModel],
) -> tuple[dict[str, JsonValue], tuple[RefFieldDescriptor, ...], tuple[SlotFieldDescriptor, ...]]:
    """Extract canonical JSON schema, Ref[P] fields, and Slot[C] fields using wire paths."""
    schema: dict[str, JsonValue] = config_model.model_json_schema()
    refs, slots = introspect_config_schema(schema)
    return schema, refs, slots


def introspect_config_schema(
    schema: Mapping[str, JsonValue],
) -> tuple[tuple[RefFieldDescriptor, ...], tuple[SlotFieldDescriptor, ...]]:
    """Extract Ref[P] and Slot[C] descriptors from a JSON Schema (shared by Tier-1 and Tier-2)."""
    introspector = _SchemaIntrospector(schema)
    introspector.walk(
        schema,
        _WalkFrame(path="", segments=(), required=True, is_collection=False, seen_refs=frozenset()),
    )
    return tuple(introspector.refs), tuple(introspector.slots)


def plugin_to_manifest(plugin: Plugin) -> PluginManifest:
    """Export a Tier-1 Python Plugin into a pure-JSON PluginManifest."""
    manifest_resources = [
        ManifestResource(
            key=(spec := get_resource_spec(res)).key,
            provides=spec.provides,
            config_schema=introspect_config_model(get_config_model(res))[0],
            host_ports=spec.host_ports,
            supports_probe=spec.supports_probe,
            title=spec.title,
            description=spec.description,
        )
        for res in plugin.resources
    ]
    manifest_operations = [
        ManifestOperation(
            key=(spec := get_operation_spec(op)).key,
            implements=spec.implements,
            config_schema=introspect_config_model(get_config_model(op))[0],
            effects=spec.effects,
            mediation=spec.mediation,
            host_ports=spec.host_ports,
            shape_rules=spec.shape_rules,
            supports_reconcile=get_reconcile_handler(op) is not None,
            tags=spec.tags,
            title=spec.title,
            description=spec.description,
        )
        for op in plugin.operations
    ]
    manifest_coordinators = [
        ManifestCoordinator(
            key=(spec := get_coordinator_spec(coord)).key,
            implements=spec.implements,
            config_schema=introspect_config_model(get_config_model(coord))[0],
            tags=spec.tags,
            title=spec.title,
            description=spec.description,
        )
        for coord in plugin.coordinators
    ]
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
