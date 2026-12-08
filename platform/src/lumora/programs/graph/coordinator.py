"""Built-in deterministic lumora.graph@1 @coordinator_type on ProgramRuntime (K-05, K-06)."""

from collections.abc import Mapping

from pydantic import BaseModel, ConfigDict, Field, JsonValue

from lumora.programs.call_support import gather_cancel_on_error
from lumora.programs.errors import ProgramExecutionError, UnresolvedJoinError
from lumora.programs.graph.models import CallStep, GraphConfig
from lumora.programs.graph.state import GraphState
from lumora.programs.graph.validation import AnalyzedGraph, validate_graph
from lumora.sdk import (
    Contract,
    ProgramCallOptions,
    ProgramRuntime,
    StreamDelivery,
    contract,
    coordinator_type,
)


class GraphInput(BaseModel):
    model_config = ConfigDict(extra="allow")


class GraphOutput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    output: dict[str, JsonValue] = Field(default_factory=dict)
    values: dict[str, JsonValue] = Field(default_factory=dict)
    executed_occurrences: tuple[str, ...] = ()


@contract("lumora.graph_io@1", family="program", title="Graph Program IO")
class GraphContract(Contract[GraphInput, GraphOutput]):
    """Generic JSON wire contract for lumora.graph@1 visual/dataflow Programs."""


class _JoinTracker:
    """Tracks JoinPolicy.ACTIVE edge activation, pruning, and reducible loop resets."""

    def __init__(self, analyzed: AnalyzedGraph, entry_steps: tuple[str, ...]) -> None:
        self._analyzed = analyzed
        self._incoming_active: dict[str, set[str]] = {uid: set() for uid in analyzed.steps_by_uid}
        self._incoming_pruned: dict[str, set[str]] = {uid: set() for uid in analyzed.steps_by_uid}
        self._ready: set[str] = set(entry_steps)
        self._pending_joins: set[str] = set()

    def pop_frontier(self) -> tuple[str, ...]:
        """Return currently ready steps strictly in lexical step.uid order (K-05)."""
        frontier = tuple(sorted(self._ready))
        self._ready.clear()
        return frontier

    def activate_edge(self, source: str, target: str) -> None:
        self._incoming_active[target].add(source)
        self._incoming_pruned[target].discard(source)
        self._pending_joins.add(target)

    def prune_edge(self, source: str, target: str) -> None:
        if source not in self._incoming_active[target]:
            self._incoming_pruned[target].add(source)

    def reset_loop_nodes(self, loop_nodes: frozenset[str], header: str) -> None:
        """Assert no active sibling remains in Loop(h) and reset join state before re-entry."""
        active_siblings = (self._ready | self._pending_joins) & (loop_nodes - {header})
        if active_siblings:
            raise ProgramExecutionError(
                f"Back-edge to loop header {header!r} cannot fire while sibling step(s) "
                f"{sorted(active_siblings)!r} remain active in Loop({header!r}) (K-05)"
            )
        for uid in loop_nodes:
            self._incoming_active[uid].clear()
            self._incoming_pruned[uid].clear()
            self._pending_joins.discard(uid)
            self._ready.discard(uid)
            for nxt in self._analyzed.successors.get(uid, ()):
                self._incoming_pruned[nxt].discard(uid)
        self._ready.add(header)

    def _non_back_preds(self, uid: str) -> tuple[str, ...]:
        return tuple(
            p for p in self._analyzed.predecessors[uid] if (p, uid) not in self._analyzed.back_edges
        )

    def _reachable_from_active(self, active_sources: set[str], *, stop_at: str) -> set[str]:
        """Reachability including outer-loop back-edges, excluding same-loop re-entry."""
        seen: set[str] = set()
        stack = [src for src in active_sources if src != stop_at]
        while stack:
            cur = stack.pop()
            if cur in seen or cur == stop_at:
                continue
            seen.add(cur)
            for nxt in self._analyzed.successors.get(cur, ()):
                if nxt == stop_at or nxt in seen:
                    continue
                if (
                    cur,
                    nxt,
                ) in self._analyzed.back_edges and stop_at in self._analyzed.natural_loops.get(
                    nxt, frozenset()
                ):
                    continue
                stack.append(nxt)
        return seen

    def promote_ready_joins(self) -> None:
        """Promote joins whose required JoinPolicy.ACTIVE predecessors have all resolved."""
        changed = True
        while changed:
            changed = False
            still_active = self._ready | self._pending_joins
            for uid in sorted(self._pending_joins):
                non_back = self._non_back_preds(uid)
                if not self._incoming_active[uid]:
                    continue
                reachable = self._reachable_from_active(still_active - {uid}, stop_at=uid)
                unresolved = [
                    p for p in non_back if p not in self._incoming_active[uid] and p in reachable
                ]
                if not unresolved:
                    self._pending_joins.remove(uid)
                    self._incoming_active[uid].clear()
                    self._incoming_pruned[uid].clear()
                    self._ready.add(uid)
                    changed = True

    def assert_no_unresolved_joins(self) -> None:
        if self._pending_joins:
            raise UnresolvedJoinError(
                f"JoinPolicy.ACTIVE stalled with unresolved join step(s): "
                f"{sorted(self._pending_joins)!r}"
            )


async def _execute_frontier_step(
    step: CallStep,
    *,
    visit: int,
    state: GraphState,
    runtime: ProgramRuntime,
) -> tuple[str, str, JsonValue]:
    occ_key = f"{step.uid}#{visit}"
    defer_refs = bool(getattr(runtime, "deferred_blob_hydration", False))
    step_input = await state.resolve_mapping(
        step.input_mapping, runtime, preserve_blob_refs=defer_refs
    )
    options = ProgramCallOptions(
        call_key=occ_key,
        occurrence_key=occ_key,
        timeout_seconds=step.timeout_seconds,
    )
    result = await runtime.invoke(step.binding, step_input, options=options)
    return step.uid, occ_key, result


@coordinator_type(
    "lumora.graph@1",
    implements=GraphContract,
    config=GraphConfig,
    tags=("core", "graph", "visual"),
    title="Visual Graph Program",
)
class GraphCoordinator:
    """Built-in deterministic visual/dataflow Program coordinator on ProgramRuntime (K-05)."""

    @staticmethod
    async def run(
        runtime: ProgramRuntime,
        cfg: GraphConfig,
        input_data: Mapping[str, JsonValue] | BaseModel,
    ) -> GraphOutput:
        analyzed = validate_graph(cfg)
        raw_in = (
            input_data.model_dump(mode="json")
            if isinstance(input_data, BaseModel)
            else dict(input_data)
        )
        state = GraphState(
            raw_in,
            cfg.channels,
            inline_threshold_bytes=cfg.inline_value_threshold_bytes,
        )
        tracker = _JoinTracker(analyzed, cfg.entry_steps)
        visits: dict[str, int] = {}
        executed_occurrences: list[str] = []
        total_executed = 0

        while True:
            frontier = tracker.pop_frontier()
            if not frontier:
                tracker.assert_no_unresolved_joins()
                break

            if total_executed + len(frontier) > cfg.max_steps:
                raise ProgramExecutionError(
                    f"Graph execution exceeded max_steps={cfg.max_steps} ceiling (K-06)"
                )

            step_tasks = []
            for uid in frontier:
                visits[uid] = visits.get(uid, 0) + 1
                step_tasks.append(
                    _execute_frontier_step(
                        analyzed.steps_by_uid[uid],
                        visit=visits[uid],
                        state=state,
                        runtime=runtime,
                    )
                )

            # Run parallel frontier concurrently; cancel survivors on failure; commit lexically.
            completed = await gather_cancel_on_error(step_tasks)
            total_executed += len(completed)

            back_edge_headers: list[tuple[str, str]] = []
            for uid, occ_key, result in completed:
                back_edge_headers.extend(
                    await _commit_step_completion(
                        uid=uid,
                        occ_key=occ_key,
                        result=result,
                        cfg=cfg,
                        analyzed=analyzed,
                        state=state,
                        tracker=tracker,
                        runtime=runtime,
                        executed_occurrences=executed_occurrences,
                    )
                )

            for _, header in back_edge_headers:
                loop_nodes = analyzed.natural_loops[header]
                state.clear_loop_results(loop_nodes)
                tracker.reset_loop_nodes(loop_nodes, header)

            tracker.promote_ready_joins()

        defer_refs = bool(getattr(runtime, "deferred_blob_hydration", False))
        final_output = (
            await state.resolve_mapping(
                cfg.output_mapping, runtime, preserve_blob_refs=defer_refs
            )
            if cfg.output_mapping
            else state.results_snapshot
        )
        return GraphOutput(
            output=final_output,
            values=state.values_snapshot,
            executed_occurrences=tuple(executed_occurrences),
        )


async def _commit_step_completion(
    *,
    uid: str,
    occ_key: str,
    result: JsonValue,
    cfg: GraphConfig,
    analyzed: AnalyzedGraph,
    state: GraphState,
    tracker: _JoinTracker,
    runtime: ProgramRuntime,
    executed_occurrences: list[str],
) -> list[tuple[str, str]]:
    step = analyzed.steps_by_uid[uid]
    await state.record_step_result_with_claim_check(
        uid, result, occurrence_key=occ_key, call_key=occ_key, runtime=runtime
    )
    executed_occurrences.append(occ_key)
    await state.apply_channel_writes(step.channel_writes, runtime)
    await runtime.emit_event(
        {"step_uid": uid, "occurrence_key": occ_key},
        delivery=StreamDelivery.DURABLE,
        event_type="graph.step_completed",
    )
    chosen, ended = await _select_next_targets(uid, cfg, analyzed, state, runtime)
    for pruned in sorted(set(analyzed.successors[uid]) - set(chosen)):
        if (uid, pruned) not in analyzed.back_edges:
            tracker.prune_edge(uid, pruned)
    if ended:
        return []
    back_edges: list[tuple[str, str]] = []
    for target in chosen:
        if (uid, target) in analyzed.back_edges:
            back_edges.append((uid, target))
        else:
            tracker.activate_edge(uid, target)
    return back_edges


async def _select_next_targets(
    uid: str,
    cfg: GraphConfig,
    analyzed: AnalyzedGraph,
    state: GraphState,
    runtime: ProgramRuntime,
) -> tuple[tuple[str, ...], bool]:
    unconditional = tuple(sorted(e.target for e in cfg.edges if e.source == uid))
    if uid in cfg.routes:
        route_targets, ended = await state.evaluate_route(cfg.routes[uid], runtime)
        if ended:
            return (), True
        combined = tuple(dict.fromkeys((*unconditional, *route_targets)))
        return combined, False
    return analyzed.successors[uid], False
