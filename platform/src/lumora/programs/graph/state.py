"""3-scope graph state (input | results | values), Artifact Claim-Check, and local routing."""

import hashlib
import json
from collections.abc import Mapping
from copy import deepcopy

from pydantic import JsonValue

from lumora.programs.errors import ProgramExecutionError
from lumora.programs.graph.models import (
    BlobArtifactRef,
    ChannelReducer,
    ChannelWrite,
    GraphRoute,
    MatchRoute,
    RuleRoute,
    StateChannel,
)
from lumora.sdk import ConditionOp, ProgramRuntime

_MISSING = object()


def _lookup_dotted(obj: object, parts: list[str]) -> object:
    current = obj
    for part in parts:
        if isinstance(current, Mapping) and part in current:
            current = current[part]
        elif isinstance(current, list) and part.isdigit() and int(part) < len(current):
            current = current[int(part)]
        else:
            return _MISSING
    return current


def _is_blob_ref(value: object) -> bool:
    return (
        isinstance(value, Mapping)
        and value.get("kind") == "blob_artifact_ref"
        and isinstance(value.get("ref"), str)
        and isinstance(value.get("sha256"), str)
    )


class GraphState:
    """3-scope deterministic state (input, results.<step>, values.<chan>) with Claim-Check."""

    def __init__(
        self,
        input_data: Mapping[str, JsonValue],
        channels: tuple[StateChannel, ...],
        *,
        inline_threshold_bytes: int = 32_768,
    ) -> None:
        self._input: dict[str, JsonValue] = deepcopy(dict(input_data))
        self._results: dict[str, JsonValue] = {}
        self._occurrence_results: dict[tuple[str, str], JsonValue] = {}
        self._channel_specs: dict[str, StateChannel] = {ch.name: ch for ch in channels}
        self._values: dict[str, JsonValue] = {}
        for ch in channels:
            if ch.default is not None:
                self._values[ch.name] = deepcopy(ch.default)
            elif ch.reducer is ChannelReducer.APPEND:
                self._values[ch.name] = []
            elif ch.reducer is ChannelReducer.MERGE_MAP:
                self._values[ch.name] = {}
            else:
                self._values[ch.name] = None
        self._threshold = inline_threshold_bytes

    @property
    def values_snapshot(self) -> dict[str, JsonValue]:
        return deepcopy(self._values)

    @property
    def results_snapshot(self) -> dict[str, JsonValue]:
        return deepcopy(self._results)

    @property
    def occurrence_results(self) -> dict[tuple[str, str], JsonValue]:
        return deepcopy(self._occurrence_results)

    def record_step_result(
        self,
        step_uid: str,
        value: JsonValue,
        *,
        occurrence_key: str,
        call_key: str,
    ) -> None:
        copied = deepcopy(value)
        self._results[step_uid] = copied
        self._occurrence_results[(occurrence_key, call_key)] = deepcopy(copied)

    def clear_loop_results(self, loop_nodes: frozenset[str]) -> None:
        """Clear results[Loop(h)] on reducible back-edge re-entry (K-05)."""
        for uid in loop_nodes:
            self._results.pop(uid, None)

    async def _hydrate_value(
        self,
        raw: JsonValue,
        runtime: ProgramRuntime,
        *,
        label: str,
    ) -> JsonValue:
        if _is_blob_ref(raw):
            assert isinstance(raw, Mapping)
            blob_bytes = await runtime.load_blob(str(raw["ref"]))
            if hashlib.sha256(blob_bytes).hexdigest() != str(raw["sha256"]):
                raise ProgramExecutionError(f"Artifact Claim-Check digest mismatch for {label!r}")
            return json.loads(blob_bytes.decode("utf-8"))
        return deepcopy(raw)

    async def _hydrate_channel(self, channel_name: str, runtime: ProgramRuntime) -> JsonValue:
        return await self._hydrate_value(
            self._values.get(channel_name), runtime, label=f"channel:{channel_name}"
        )

    async def _spill_if_large(self, value: JsonValue, runtime: ProgramRuntime) -> JsonValue:
        encoded = json.dumps(value, sort_keys=True, separators=(",", ":")).encode("utf-8")
        if len(encoded) <= self._threshold:
            return value
        digest = hashlib.sha256(encoded).hexdigest()
        ref = await runtime.store_blob(encoded, media_type="application/json")
        return BlobArtifactRef(ref=ref, size_bytes=len(encoded), sha256=digest).model_dump(
            mode="json"
        )

    async def resolve_expr(self, expr: str, runtime: ProgramRuntime) -> JsonValue:
        cleaned = expr.strip()
        if cleaned.startswith("$literal:"):
            return json.loads(cleaned[len("$literal:") :])
        if cleaned == "input":
            return deepcopy(self._input)
        if cleaned.startswith("input."):
            val = _lookup_dotted(self._input, cleaned[len("input.") :].split("."))
            return None if val is _MISSING else deepcopy(val)  # type: ignore[return-value]
        if cleaned.startswith("results."):
            parts = cleaned[len("results.") :].split(".")
            step_uid = parts[0]
            if step_uid not in self._results:
                return None
            base = await self._hydrate_value(
                self._results[step_uid], runtime, label=f"result:{step_uid}"
            )
            if len(parts) == 1:
                return base
            val = _lookup_dotted(base, parts[1:])
            return None if val is _MISSING else deepcopy(val)  # type: ignore[return-value]
        if cleaned.startswith("values."):
            parts = cleaned[len("values.") :].split(".")
            chan_name = parts[0]
            base = await self._hydrate_channel(chan_name, runtime)
            if len(parts) == 1:
                return base
            val = _lookup_dotted(base, parts[1:])
            return None if val is _MISSING else deepcopy(val)  # type: ignore[return-value]
        raise ProgramExecutionError(f"Unsupported graph expression {expr!r}")

    async def apply_channel_writes(
        self,
        writes: tuple[ChannelWrite, ...],
        runtime: ProgramRuntime,
    ) -> None:
        for write in writes:
            spec = self._channel_specs[write.channel]
            val = await self.resolve_expr(write.source_expr, runtime)
            if spec.reducer is ChannelReducer.SINGLE:
                new_val = val
            elif spec.reducer is ChannelReducer.APPEND:
                existing = await self._hydrate_channel(write.channel, runtime)
                items = list(existing) if isinstance(existing, list) else []
                items.append(val)
                new_val = items
            else:  # MERGE_MAP
                existing = await self._hydrate_channel(write.channel, runtime)
                merged = dict(existing) if isinstance(existing, Mapping) else {}
                if not isinstance(val, Mapping):
                    raise ProgramExecutionError(
                        f"MERGE_MAP channel {write.channel!r} requires a JSON object write"
                    )
                merged.update(val)
                new_val = merged
            self._values[write.channel] = await self._spill_if_large(new_val, runtime)

    async def resolve_mapping(
        self,
        mapping: Mapping[str, str],
        runtime: ProgramRuntime,
    ) -> dict[str, JsonValue]:
        out: dict[str, JsonValue] = {}
        for key, expr in mapping.items():
            out[key] = await self.resolve_expr(expr, runtime)
        return out

    async def evaluate_route(
        self,
        route: GraphRoute,
        runtime: ProgramRuntime,
    ) -> tuple[tuple[str, ...], bool]:
        """Evaluate MatchRoute / RuleRoute purely locally with ZERO worker dispatches (K-05)."""
        if isinstance(route, MatchRoute):
            actual = await self.resolve_expr(route.source_expr, runtime)
            for case in route.cases:
                if actual == case.equals:
                    return case.targets, case.end
            return route.default_targets, route.default_end

        assert isinstance(route, RuleRoute)
        for clause in route.rules:
            actual = await self.resolve_expr(clause.path, runtime)
            if _match_rule_op(actual, clause.op, clause.value):
                return clause.targets, clause.end
        return route.default_targets, route.default_end


def _match_rule_op(actual: JsonValue, op: ConditionOp, expected: JsonValue) -> bool:
    if op is ConditionOp.EXISTS:
        return actual is not None
    if op is ConditionOp.TRUTHY:
        return bool(actual)
    if op is ConditionOp.FALSY:
        return not bool(actual)
    if op is ConditionOp.EQUALS:
        return actual == expected
    if op is ConditionOp.NOT_EQUALS:
        return actual != expected
    if op is ConditionOp.IN:
        return isinstance(expected, list) and actual in expected
    return False
