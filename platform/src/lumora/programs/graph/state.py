"""3-scope graph state (input | results | values), Artifact Claim-Check, and local routing."""

import json
from collections.abc import Mapping
from copy import deepcopy

from pydantic import JsonValue

from lumora.programs.blobs import (
    hydrate_json_with_reader,
    is_blob_ref_payload,
    spill_json_with_writer,
)
from lumora.programs.errors import ProgramExecutionError
from lumora.programs.graph.models import (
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

    async def record_step_result_with_claim_check(
        self,
        step_uid: str,
        value: JsonValue,
        *,
        occurrence_key: str,
        call_key: str,
        runtime: ProgramRuntime,
    ) -> None:
        """Record a step result, spilling oversized payloads to Claim-Check BlobStore."""
        stored = await self._spill_if_large(deepcopy(value), runtime)
        self._results[step_uid] = stored
        self._occurrence_results[(occurrence_key, call_key)] = deepcopy(stored)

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
        return deepcopy(
            await hydrate_json_with_reader(raw, runtime.load_blob, label=label)
        )

    async def _hydrate_channel(self, channel_name: str, runtime: ProgramRuntime) -> JsonValue:
        return await self._hydrate_value(
            self._values.get(channel_name), runtime, label=f"channel:{channel_name}"
        )

    async def _spill_if_large(self, value: JsonValue, runtime: ProgramRuntime) -> JsonValue:
        return await spill_json_with_writer(
            value,
            lambda raw, media_type: runtime.store_blob(raw, media_type=media_type),
            threshold_bytes=self._threshold,
        )

    async def _resolve_ref_or_hydrate(
        self,
        raw: JsonValue,
        parts: list[str],
        runtime: ProgramRuntime,
        *,
        label: str,
        preserve_blob_refs: bool = False,
    ) -> JsonValue:
        if is_blob_ref_payload(raw) and isinstance(raw, Mapping):
            if not parts and preserve_blob_refs:
                return deepcopy(dict(raw))
            project_fn = getattr(runtime, "project_blob", None)
            if parts and callable(project_fn):
                projected = await project_fn(
                    ref=str(raw["ref"]),
                    sha256=str(raw["sha256"]),
                    path=tuple(parts),
                    threshold_bytes=self._threshold,
                )
                return deepcopy(projected)
        if preserve_blob_refs:
            if not parts:
                return deepcopy(raw)
            cur: object = raw
            for idx, part in enumerate(parts):
                if is_blob_ref_payload(cur) and isinstance(cur, Mapping):
                    return await self._resolve_ref_or_hydrate(
                        cur, parts[idx:], runtime, label=label, preserve_blob_refs=True
                    )
                if isinstance(cur, Mapping) and part in cur:
                    cur = cur[part]
                elif isinstance(cur, list) and part.isdigit() and int(part) < len(cur):
                    cur = cur[int(part)]
                else:
                    return None
            return deepcopy(cur)  # type: ignore[return-value]
        base = await self._hydrate_value(raw, runtime, label=label)
        if not parts:
            return base
        val = _lookup_dotted(base, parts)
        return None if val is _MISSING else deepcopy(val)  # type: ignore[return-value]

    async def resolve_expr(
        self, expr: str, runtime: ProgramRuntime, *, preserve_blob_refs: bool = False
    ) -> JsonValue:
        cleaned = expr.strip()
        if cleaned.startswith("$literal:"):
            return json.loads(cleaned[len("$literal:") :])
        if cleaned == "input":
            return await self._resolve_ref_or_hydrate(
                self._input,
                [],
                runtime,
                label="input",
                preserve_blob_refs=preserve_blob_refs,
            )
        if cleaned.startswith("input."):
            return await self._resolve_ref_or_hydrate(
                self._input,
                cleaned[len("input.") :].split("."),
                runtime,
                label="input",
                preserve_blob_refs=preserve_blob_refs,
            )
        if cleaned.startswith("results."):
            parts = cleaned[len("results.") :].split(".")
            step_uid = parts[0]
            if step_uid not in self._results:
                return None
            return await self._resolve_ref_or_hydrate(
                self._results[step_uid],
                parts[1:],
                runtime,
                label=f"result:{step_uid}",
                preserve_blob_refs=preserve_blob_refs,
            )
        if cleaned.startswith("values."):
            parts = cleaned[len("values.") :].split(".")
            chan_name = parts[0]
            return await self._resolve_ref_or_hydrate(
                self._values.get(chan_name),
                parts[1:],
                runtime,
                label=f"channel:{chan_name}",
                preserve_blob_refs=preserve_blob_refs,
            )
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
        *,
        preserve_blob_refs: bool = False,
    ) -> dict[str, JsonValue]:
        out: dict[str, JsonValue] = {}
        for key, expr in mapping.items():
            out[key] = await self.resolve_expr(
                expr, runtime, preserve_blob_refs=preserve_blob_refs
            )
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
