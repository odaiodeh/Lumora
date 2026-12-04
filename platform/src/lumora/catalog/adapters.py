"""Pure-data ContractAdapter mapping evaluator (K-01 — zero Python callbacks)."""

import json
from collections.abc import Mapping

from pydantic import JsonValue

from lumora.catalog.errors import AdapterResolutionError
from lumora.sdk import ContractAdapter, portable_json


def _read_expression(expr: str, source: Mapping[str, JsonValue]) -> JsonValue:
    if expr == "$":
        return dict(source)
    if expr.startswith("const:"):
        raw = expr[len("const:") :]
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise AdapterResolutionError(
                f"Invalid JSON literal in ContractAdapter expression {expr!r}: {exc.msg}"
            ) from exc
        return portable_json(parsed)

    path = expr[2:] if expr.startswith("$.") else expr
    if not path or any(not part.strip() for part in path.split(".")):
        raise AdapterResolutionError(f"Invalid mapping path expression {expr!r}")

    current: object = source
    for segment in path.split("."):
        if not isinstance(current, Mapping) or segment not in current:
            raise AdapterResolutionError(
                f"Mapping expression {expr!r} failed: missing key {segment!r}"
            )
        current = current[segment]
    return portable_json(current)


def _assign_dotted(target: dict[str, JsonValue], target_path: str, value: JsonValue) -> None:
    parts = target_path.split(".")
    if not parts or any(not p.strip() for p in parts):
        raise AdapterResolutionError(f"Invalid target field path {target_path!r}")
    cursor = target
    for segment in parts[:-1]:
        existing = cursor.get(segment)
        if existing is None:
            next_obj: dict[str, JsonValue] = {}
            cursor[segment] = next_obj
            cursor = next_obj
        elif isinstance(existing, dict):
            cursor = existing
        else:
            raise AdapterResolutionError(
                f"Conflicting nested mapping target at {target_path!r}: "
                f"{segment!r} is not an object"
            )
    cursor[parts[-1]] = value


def _assert_disjoint_targets(mapping: Mapping[str, str]) -> None:
    parsed_paths: list[tuple[str, tuple[str, ...]]] = []
    for target_path in mapping:
        parts = tuple(target_path.split("."))
        if not parts or any(not p.strip() for p in parts):
            raise AdapterResolutionError(f"Invalid target field path {target_path!r}")
        parsed_paths.append((target_path, parts))
    parsed_paths.sort(key=lambda item: item[1])
    for idx in range(len(parsed_paths) - 1):
        path_a, parts_a = parsed_paths[idx]
        path_b, parts_b = parsed_paths[idx + 1]
        if len(parts_a) < len(parts_b) and parts_b[: len(parts_a)] == parts_a:
            raise AdapterResolutionError(
                f"Overlapping mapping destination paths {path_a!r} and {path_b!r}"
            )


def evaluate_mapping(
    mapping: Mapping[str, str],
    source_payload: Mapping[str, JsonValue],
) -> dict[str, JsonValue]:
    """Deterministically transform a JSON object using pure-data field mappings."""
    if not mapping:
        return dict(source_payload)
    _assert_disjoint_targets(mapping)
    result: dict[str, JsonValue] = {}
    for target_path, expr in sorted(mapping.items()):
        value = _read_expression(expr, source_payload)
        _assign_dotted(result, target_path, value)
    return result


class ContractAdapterEngine:
    """Applies pure-data ContractAdapters across inputs, outputs, and stream events."""

    def adapt_input(
        self,
        adapter: ContractAdapter,
        target_input: Mapping[str, JsonValue],
    ) -> dict[str, JsonValue]:
        return evaluate_mapping(adapter.input_mapping, target_input)

    def adapt_output(
        self,
        adapter: ContractAdapter,
        source_output: Mapping[str, JsonValue],
    ) -> dict[str, JsonValue]:
        return evaluate_mapping(adapter.output_mapping, source_output)

    def adapt_event(
        self,
        adapter: ContractAdapter,
        source_event: Mapping[str, JsonValue],
    ) -> dict[str, JsonValue]:
        return evaluate_mapping(adapter.event_mapping, source_event)
