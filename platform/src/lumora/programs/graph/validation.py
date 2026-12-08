"""Static validation & dominator-tree reducibility analysis for lumora.graph@1 (K-05)."""

import json
from dataclasses import dataclass

from lumora.programs.errors import GraphValidationError, IrreducibleLoopError
from lumora.programs.graph.models import CallStep, GraphConfig, GraphRoute, MatchRoute, RuleRoute
from lumora.sdk import OperationBinding, ProgramBinding

_SYNTHETIC_ENTRY = "__entry__"


@dataclass(frozen=True)
class AnalyzedGraph:
    """Validated topology, dominators, back-edges, and natural loops for lumora.graph@1."""

    steps_by_uid: dict[str, CallStep]
    successors: dict[str, tuple[str, ...]]
    predecessors: dict[str, tuple[str, ...]]
    dominators: dict[str, frozenset[str]]
    back_edges: frozenset[tuple[str, str]]
    natural_loops: dict[str, frozenset[str]]


def _validate_scope_expr(expr: str, *, step_uids: set[str], channel_names: set[str]) -> None:
    cleaned = expr.strip()
    if cleaned.startswith("$literal:"):
        raw_literal = cleaned[len("$literal:") :]
        try:
            json.loads(raw_literal)
        except json.JSONDecodeError as exc:
            raise GraphValidationError(
                f"Invalid JSON in $literal expression at pos {exc.pos}: {exc.msg}"
            ) from None
        return
    if cleaned == "input" or cleaned.startswith("input."):
        return
    if cleaned.startswith("results."):
        rest = cleaned[len("results.") :]
        step_uid = rest.split(".", 1)[0]
        if step_uid not in step_uids:
            raise GraphValidationError(f"Expression {expr!r} references unknown step {step_uid!r}")
        return
    if cleaned.startswith("values."):
        rest = cleaned[len("values.") :]
        chan = rest.split(".", 1)[0]
        if chan not in channel_names:
            raise GraphValidationError(
                f"Expression {expr!r} references undeclared channel {chan!r}"
            )
        return
    raise GraphValidationError(
        f"Invalid 3-scope expression {expr!r}: must start with 'input', 'results.<step>', "
        "'values.<chan>', or '$literal:'"
    )


def _route_targets(route: GraphRoute) -> list[str]:
    targets: list[str] = []
    if isinstance(route, MatchRoute):
        for case in route.cases:
            targets.extend(case.targets)
        targets.extend(route.default_targets)
    elif isinstance(route, RuleRoute):
        for clause in route.rules:
            targets.extend(clause.targets)
        targets.extend(route.default_targets)
    return targets


def _compute_dominators(
    nodes: set[str],
    predecessors: dict[str, set[str]],
) -> dict[str, set[str]]:
    all_nodes = set(nodes)
    dom: dict[str, set[str]] = {n: set(all_nodes) for n in all_nodes}
    dom[_SYNTHETIC_ENTRY] = {_SYNTHETIC_ENTRY}
    changed = True
    while changed:
        changed = False
        for node in sorted(all_nodes):
            if node == _SYNTHETIC_ENTRY:
                continue
            preds = predecessors.get(node, set()) & all_nodes
            if not preds:
                new_dom = {node}
            else:
                new_dom = set.intersection(*(dom[p] for p in preds)) | {node}
            if new_dom != dom[node]:
                dom[node] = new_dom
                changed = True
    return dom


def _assert_dag_without_back_edges(
    reachable: set[str],
    successors: dict[str, set[str]],
    back_edges: set[tuple[str, str]],
) -> None:
    """A flowgraph is reducible iff removing all dominator back-edges leaves a DAG."""
    state: dict[str, int] = {}  # 0=unvisited, 1=visiting, 2=done

    def dfs(node: str) -> None:
        state[node] = 1
        for nxt in sorted(successors.get(node, set())):
            if nxt not in reachable or (node, nxt) in back_edges:
                continue
            st = state.get(nxt, 0)
            if st == 1:
                raise IrreducibleLoopError(
                    f"Irreducible (multi-entry) loop detected involving edge {node!r} -> {nxt!r} "
                    "(K-05 allows reducible loops only)"
                )
            if st == 0:
                dfs(nxt)
        state[node] = 2

    for node in sorted(reachable):
        if state.get(node, 0) == 0:
            dfs(node)


def _natural_loop(
    header: str,
    tail: str,
    predecessors: dict[str, set[str]],
    reachable: set[str],
) -> frozenset[str]:
    loop_nodes: set[str] = {header, tail}
    stack: list[str] = [] if tail == header else [tail]
    while stack:
        cur = stack.pop()
        for pred in predecessors.get(cur, set()):
            if pred in reachable and pred != _SYNTHETIC_ENTRY and pred not in loop_nodes:
                loop_nodes.add(pred)
                stack.append(pred)
    return frozenset(loop_nodes)


def _build_adjacency(
    cfg: GraphConfig,
    step_uids: set[str],
    channel_names: set[str],
) -> tuple[dict[str, set[str]], dict[str, set[str]]]:
    succ_sets: dict[str, set[str]] = {uid: set() for uid in step_uids}
    pred_sets: dict[str, set[str]] = {uid: set() for uid in step_uids}
    succ_sets[_SYNTHETIC_ENTRY] = set(cfg.entry_steps)
    pred_sets[_SYNTHETIC_ENTRY] = set()
    for entry in cfg.entry_steps:
        pred_sets[entry].add(_SYNTHETIC_ENTRY)

    for edge in cfg.edges:
        if edge.source not in step_uids or edge.target not in step_uids:
            raise GraphValidationError(
                f"Edge {edge.source!r} -> {edge.target!r} names unknown step"
            )
        succ_sets[edge.source].add(edge.target)
        pred_sets[edge.target].add(edge.source)

    for src, route in cfg.routes.items():
        if src not in step_uids:
            raise GraphValidationError(f"Route source {src!r} names unknown step")
        if isinstance(route, MatchRoute):
            _validate_scope_expr(
                route.source_expr, step_uids=step_uids, channel_names=channel_names
            )
        else:
            for clause in route.rules:
                _validate_scope_expr(clause.path, step_uids=step_uids, channel_names=channel_names)
        for target in _route_targets(route):
            if target not in step_uids:
                raise GraphValidationError(f"Route from {src!r} targets unknown step {target!r}")
            succ_sets[src].add(target)
            pred_sets[target].add(src)
    return succ_sets, pred_sets


def _collect_reachable_nodes(succ_sets: dict[str, set[str]]) -> set[str]:
    reachable: set[str] = set()
    queue = [_SYNTHETIC_ENTRY]
    while queue:
        cur = queue.pop()
        if cur in reachable:
            continue
        reachable.add(cur)
        for nxt in succ_sets.get(cur, set()):
            if nxt not in reachable:
                queue.append(nxt)
    return reachable


def _validate_step_expressions(
    cfg: GraphConfig,
    *,
    step_uids: set[str],
    channel_names: set[str],
) -> None:
    declared_envs = set(cfg.environments)
    for step in cfg.steps:
        if isinstance(step.binding, OperationBinding) and step.binding.environment is not None:
            if step.binding.environment not in declared_envs:
                raise GraphValidationError(
                    f"Step {step.uid!r} targets undeclared environment "
                    f"{step.binding.environment!r}"
                )
        if isinstance(step.binding, ProgramBinding) and step.binding.environment_imports:
            for child_env, parent_env in step.binding.environment_imports.items():
                if parent_env not in declared_envs:
                    raise GraphValidationError(
                        f"Step {step.uid!r} imports undeclared parent environment "
                        f"{parent_env!r} as {child_env!r}"
                    )
        for expr in step.input_mapping.values():
            _validate_scope_expr(expr, step_uids=step_uids, channel_names=channel_names)
        for write in step.channel_writes:
            if write.channel not in channel_names:
                raise GraphValidationError(
                    f"Step {step.uid!r} writes undeclared channel {write.channel!r}"
                )
            _validate_scope_expr(
                write.source_expr, step_uids=step_uids, channel_names=channel_names
            )
    for expr in cfg.output_mapping.values():
        _validate_scope_expr(expr, step_uids=step_uids, channel_names=channel_names)


def validate_graph(cfg: GraphConfig) -> AnalyzedGraph:
    """Validate lumora.graph@1 structure, 3-scope references, and loop reducibility (K-05)."""
    steps_by_uid: dict[str, CallStep] = {}
    for step in cfg.steps:
        if step.uid in steps_by_uid:
            raise GraphValidationError(f"Duplicate CallStep uid {step.uid!r}")
        steps_by_uid[step.uid] = step
    step_uids = set(steps_by_uid)

    channel_names: set[str] = set()
    for ch in cfg.channels:
        if ch.name in channel_names:
            raise GraphValidationError(f"Duplicate state channel {ch.name!r}")
        channel_names.add(ch.name)

    for entry in cfg.entry_steps:
        if entry not in step_uids:
            raise GraphValidationError(f"Unknown entry step {entry!r}")

    succ_sets, pred_sets = _build_adjacency(cfg, step_uids, channel_names)
    _validate_step_expressions(cfg, step_uids=step_uids, channel_names=channel_names)
    reachable = _collect_reachable_nodes(succ_sets)

    dom = _compute_dominators(reachable, pred_sets)
    back_edges = {
        (src, dst)
        for src in reachable
        if src != _SYNTHETIC_ENTRY
        for dst in succ_sets.get(src, set())
        if dst in reachable and dst in dom[src]
    }
    _assert_dag_without_back_edges(reachable, succ_sets, back_edges)

    loops: dict[str, set[str]] = {}
    for tail, header in back_edges:
        loops.setdefault(header, set()).update(_natural_loop(header, tail, pred_sets, reachable))

    return AnalyzedGraph(
        steps_by_uid=steps_by_uid,
        successors={uid: tuple(sorted(succ_sets[uid])) for uid in step_uids},
        predecessors={
            uid: tuple(sorted(p for p in pred_sets[uid] if p != _SYNTHETIC_ENTRY))
            for uid in step_uids
        },
        dominators={k: frozenset(v - {_SYNTHETIC_ENTRY}) for k, v in dom.items() if k in step_uids},
        back_edges=frozenset(back_edges),
        natural_loops={h: frozenset(nodes) for h, nodes in loops.items()},
    )
