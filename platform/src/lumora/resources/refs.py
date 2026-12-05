"""Concrete Ref[Port] edge extraction over canonical wire config documents (DP3, K-02)."""

from collections.abc import Mapping
from dataclasses import dataclass
from uuid import UUID

from pydantic import JsonValue

from lumora.catalog import RefFieldDescriptor
from lumora.resources.errors import ResourceValidationError
from lumora.sdk import Scope


@dataclass(frozen=True)
class RefEdge:
    """Resolved concrete Ref[Port] edge extracted from a Resource or Operation config."""

    field_path: str
    concrete_path: str
    target_id: UUID
    required_port: str
    scope: Scope


def _parse_ref_uuid(raw: object, *, concrete_path: str) -> UUID:
    if isinstance(raw, UUID):
        return raw
    if isinstance(raw, str):
        if raw.startswith("$ref:"):
            raise ResourceValidationError(
                f"Legacy '$ref:' string at {concrete_path!r} is forbidden in v4"
            )
        try:
            return UUID(raw)
        except ValueError as exc:
            raise ResourceValidationError(f"Invalid Resource UUID at {concrete_path!r}") from exc
    raise ResourceValidationError(
        f"Expected Resource UUID at {concrete_path!r}, got {type(raw).__name__}"
    )


def _walk_array_segment(
    current: object,
    head: str,
    tail: tuple[str, ...],
    *,
    concrete_path: str,
    field: RefFieldDescriptor,
    out: list[RefEdge],
) -> None:
    if not isinstance(current, (list, tuple)):
        raise ResourceValidationError(
            f"Expected array at {concrete_path!r}, got {type(current).__name__}"
        )
    if head == "[]":
        for idx, item in enumerate(current):
            _walk_segments(
                item, tail, concrete_path=f"{concrete_path}[{idx}]", field=field, out=out
            )
        return
    idx = int(head[1:-1])
    if idx < len(current):
        _walk_segments(
            current[idx], tail, concrete_path=f"{concrete_path}[{idx}]", field=field, out=out
        )


def _walk_mapping_segment(
    current: object,
    head: str,
    tail: tuple[str, ...],
    *,
    concrete_path: str,
    field: RefFieldDescriptor,
    out: list[RefEdge],
) -> None:
    if not isinstance(current, Mapping):
        raise ResourceValidationError(
            f"Expected object at {concrete_path!r}, got {type(current).__name__}"
        )
    if head == "*":
        for map_key, map_val in current.items():
            next_path = f"{concrete_path}.{map_key}" if concrete_path else str(map_key)
            _walk_segments(map_val, tail, concrete_path=next_path, field=field, out=out)
        return
    if head not in current:
        return
    next_path = f"{concrete_path}.{head}" if concrete_path else head
    _walk_segments(current[head], tail, concrete_path=next_path, field=field, out=out)


def _walk_segments(
    current: object,
    segments: tuple[str, ...],
    *,
    concrete_path: str,
    field: RefFieldDescriptor,
    out: list[RefEdge],
) -> None:
    if current is None:
        return
    if not segments:
        out.append(
            RefEdge(
                field_path=field.path,
                concrete_path=concrete_path,
                target_id=_parse_ref_uuid(current, concrete_path=concrete_path),
                required_port=field.port_key,
                scope=field.scope,
            )
        )
        return
    head, tail = segments[0], segments[1:]
    if head == "[]" or (head.startswith("[") and head.endswith("]")):
        _walk_array_segment(current, head, tail, concrete_path=concrete_path, field=field, out=out)
    else:
        _walk_mapping_segment(
            current, head, tail, concrete_path=concrete_path, field=field, out=out
        )


def extract_ref_edges(
    config: Mapping[str, JsonValue],
    ref_fields: tuple[RefFieldDescriptor, ...],
) -> tuple[RefEdge, ...]:
    """Extract every concrete Ref[Port] edge from a canonical wire config document."""
    edges: list[RefEdge] = []
    for field in ref_fields:
        segments = field.segments or tuple(part for part in field.path.split(".") if part)
        _walk_segments(config, segments, concrete_path="", field=field, out=edges)
    return tuple(edges)
