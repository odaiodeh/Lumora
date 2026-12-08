import type { CallStep, GraphDraft, GraphRoute, NamedEnvironmentSpec } from "../contracts";
import { collectLogicalEdges, type NodePosition } from "./graphLayout";

export interface GraphValidationIssue {
  severity: "error" | "warning";
  path: string;
  message: string;
}

export function detectLoopBackEdges(graph: GraphDraft): Set<string> {
  const adj = new Map<string, string[]>();
  for (const edge of collectLogicalEdges(graph)) {
    const list = adj.get(edge.source) ?? [];
    list.push(edge.target);
    adj.set(edge.source, list);
  }
  const backEdges = new Set<string>();
  const visited = new Set<string>();
  const activeStack = new Set<string>();

  const dfs = (uid: string): void => {
    visited.add(uid);
    activeStack.add(uid);
    for (const next of adj.get(uid) ?? []) {
      if (activeStack.has(next)) {
        backEdges.add(`${uid}->${next}`);
      } else if (!visited.has(next)) {
        dfs(next);
      }
    }
    activeStack.delete(uid);
  };

  for (const entry of graph.entry_steps) {
    if (!visited.has(entry)) dfs(entry);
  }
  for (const step of graph.steps) {
    if (!visited.has(step.uid)) dfs(step.uid);
  }
  return backEdges;
}

export function validateGraphSemantics(graph: GraphDraft): GraphValidationIssue[] {
  const issues: GraphValidationIssue[] = [];
  const stepIds = new Set<string>();
  for (const step of graph.steps) {
    if (stepIds.has(step.uid)) {
      issues.push({ severity: "error", path: `steps.${step.uid}`, message: "Duplicate step uid" });
    }
    stepIds.add(step.uid);
  }
  if (graph.steps.length === 0) {
    issues.push({ severity: "error", path: "steps", message: "Graph requires at least one CallStep" });
  }
  if (graph.entry_steps.length === 0 && graph.steps.length > 0) {
    issues.push({
      severity: "error",
      path: "entry_steps",
      message: "Select at least one entry CallStep",
    });
  }
  for (const entry of graph.entry_steps) {
    if (!stepIds.has(entry)) {
      issues.push({
        severity: "error",
        path: "entry_steps",
        message: `Entry step '${entry}' does not exist`,
      });
    }
  }
  for (const edge of collectLogicalEdges(graph)) {
    if (!stepIds.has(edge.source) || !stepIds.has(edge.target)) {
      issues.push({
        severity: "error",
        path: `edges.${edge.source}->${edge.target}`,
        message: "Edge references an unknown CallStep",
      });
    }
  }
  const declaredEnvs = new Set(Object.keys(graph.environments ?? {}));
  for (const step of graph.steps) {
    if (step.binding.kind === "operation" && step.binding.environment) {
      if (!declaredEnvs.has(step.binding.environment)) {
        issues.push({
          severity: "error",
          path: `steps.${step.uid}.binding.environment`,
          message: `Step '${step.uid}' targets undeclared environment '${step.binding.environment}'`,
        });
      }
    }
    if (step.binding.kind === "program") {
      for (const [childEnv, parentEnv] of Object.entries(step.binding.environment_imports ?? {})) {
        if (!declaredEnvs.has(parentEnv)) {
          issues.push({
            severity: "error",
            path: `steps.${step.uid}.binding.environment_imports.${childEnv}`,
            message: `Step '${step.uid}' imports undeclared parent environment '${parentEnv}'`,
          });
        }
      }
    }
  }
  const loops = detectLoopBackEdges(graph);
  if (loops.size > 0 && graph.max_steps > 500) {
    issues.push({
      severity: "warning",
      path: "max_steps",
      message: `Loop back-edge detected with high max_steps=${graph.max_steps}; bound visit guard cleanly`,
    });
  }
  return issues;
}

export function mutateGraphAddStep(
  graph: GraphDraft,
  step: CallStep,
  position?: NodePosition,
): GraphDraft {
  const nextEntry = graph.entry_steps.length === 0 ? [step.uid] : graph.entry_steps;
  const positions = { ...(graph.layout?.positions ?? {}) };
  positions[step.uid] = position ?? { x: 100 + graph.steps.length * 290, y: 140 };
  return {
    ...graph,
    entry_steps: nextEntry,
    steps: [...graph.steps, step],
    layout: { positions, viewport: graph.layout?.viewport ?? {} },
  };
}

export function mutateGraphUpdateStep(graph: GraphDraft, updated: CallStep): GraphDraft {
  return {
    ...graph,
    steps: graph.steps.map((s) => (s.uid === updated.uid ? updated : s)),
  };
}

export function mutateGraphDeleteStep(graph: GraphDraft, uid: string): GraphDraft {
  const nextRoutes: Record<string, GraphRoute> = {};
  for (const [source, route] of Object.entries(graph.routes)) {
    if (source === uid) continue;
    if (route.kind === "match") {
      nextRoutes[source] = {
        ...route,
        cases: route.cases.map((c) => ({ ...c, targets: c.targets.filter((t) => t !== uid) })),
        default_targets: route.default_targets.filter((t) => t !== uid),
      };
    } else {
      nextRoutes[source] = {
        ...route,
        rules: route.rules.map((r) => ({ ...r, targets: r.targets.filter((t) => t !== uid) })),
        default_targets: route.default_targets.filter((t) => t !== uid),
      };
    }
  }
  const positions = { ...(graph.layout?.positions ?? {}) };
  delete positions[uid];
  return {
    ...graph,
    entry_steps: graph.entry_steps.filter((id) => id !== uid),
    steps: graph.steps.filter((s) => s.uid !== uid),
    edges: graph.edges.filter((e) => e.source !== uid && e.target !== uid),
    routes: nextRoutes,
    layout: { positions, viewport: graph.layout?.viewport ?? {} },
  };
}

export function mutateGraphConnectEdge(
  graph: GraphDraft,
  source: string,
  target: string,
): GraphDraft {
  if (graph.edges.some((e) => e.source === source && e.target === target)) {
    return graph;
  }
  return { ...graph, edges: [...graph.edges, { source, target }] };
}

export function mutateGraphDeleteEdge(
  graph: GraphDraft,
  source: string,
  target: string,
): GraphDraft {
  return {
    ...graph,
    edges: graph.edges.filter((e) => !(e.source === source && e.target === target)),
  };
}

export function mutateGraphUpsertRoute(
  graph: GraphDraft,
  sourceUid: string,
  route: GraphRoute | null,
): GraphDraft {
  const nextRoutes = { ...graph.routes };
  if (route === null) {
    delete nextRoutes[sourceUid];
  } else {
    nextRoutes[sourceUid] = route;
  }
  return { ...graph, routes: nextRoutes };
}

function collectRouteTargets(route: GraphRoute | undefined): string[] {
  if (!route) return [];
  const seen = new Set<string>();
  const ordered: string[] = [];
  const add = (uid: string): void => {
    if (!seen.has(uid)) {
      seen.add(uid);
      ordered.push(uid);
    }
  };
  if (route.kind === "match") {
    for (const c of route.cases) c.targets.forEach(add);
  } else {
    for (const r of route.rules) r.targets.forEach(add);
  }
  route.default_targets.forEach(add);
  return ordered;
}

/** Atomically convert between Direct edges, MatchRoute, and RuleRoute while preserving targets. */
export function mutateGraphConvertRouteMode(
  graph: GraphDraft,
  sourceUid: string,
  targetUid: string,
  nextMode: "direct" | "match" | "rule",
): GraphDraft {
  const existingRoute = graph.routes[sourceUid];
  const routeTargets = collectRouteTargets(existingRoute);
  const directTargets = graph.edges.filter((e) => e.source === sourceUid).map((e) => e.target);
  const allTargets = Array.from(new Set([...routeTargets, ...directTargets, targetUid]));

  if (nextMode === "direct") {
    const nextRoutes = { ...graph.routes };
    delete nextRoutes[sourceUid];
    const nextEdges = [...graph.edges];
    for (const tgt of allTargets) {
      if (!nextEdges.some((e) => e.source === sourceUid && e.target === tgt)) {
        nextEdges.push({ source: sourceUid, target: tgt });
      }
    }
    return { ...graph, edges: nextEdges, routes: nextRoutes };
  }

  const remainingEdges = graph.edges.filter((e) => !(e.source === sourceUid && e.target === targetUid));
  const otherTargets = allTargets.filter((t) => t !== targetUid);
  const route: GraphRoute =
    nextMode === "match"
      ? {
          kind: "match",
          source_expr: `results.${sourceUid}.status`,
          cases: [{ equals: "ok", targets: [targetUid], end: false }],
          default_targets: otherTargets,
          default_end: otherTargets.length === 0,
        }
      : {
          kind: "rule",
          rules: [
            {
              path: `results.${sourceUid}.retry`,
              op: "truthy",
              value: null,
              targets: [targetUid],
              end: false,
            },
          ],
          default_targets: otherTargets,
          default_end: otherTargets.length === 0,
        };
  return {
    ...graph,
    edges: remainingEdges,
    routes: { ...graph.routes, [sourceUid]: route },
  };
}

export function applyNodePositions(
  graph: GraphDraft,
  positions: Record<string, NodePosition>,
): GraphDraft {
  return {
    ...graph,
    layout: {
      positions: { ...(graph.layout?.positions ?? {}), ...positions },
      viewport: graph.layout?.viewport ?? {},
    },
  };
}

export function mutateGraphSetEnvironment(
  graph: GraphDraft,
  name: string,
  spec: NamedEnvironmentSpec,
): GraphDraft {
  return {
    ...graph,
    environments: {
      ...(graph.environments ?? {}),
      [name]: spec,
    },
  };
}

export function mutateGraphDeleteEnvironment(graph: GraphDraft, name: string): GraphDraft {
  const nextEnvs = { ...(graph.environments ?? {}) };
  delete nextEnvs[name];
  const nextSteps = graph.steps.map((step) => {
    if (step.binding.kind === "operation" && step.binding.environment === name) {
      return { ...step, binding: { ...step.binding, environment: null } };
    }
    if (step.binding.kind === "program") {
      const nextImports: Record<string, string> = {};
      let changed = false;
      for (const [childKey, parentKey] of Object.entries(step.binding.environment_imports ?? {})) {
        if (parentKey === name) {
          changed = true;
        } else {
          nextImports[childKey] = parentKey;
        }
      }
      if (changed) {
        return { ...step, binding: { ...step.binding, environment_imports: nextImports } };
      }
    }
    return step;
  });
  return { ...graph, environments: nextEnvs, steps: nextSteps };
}
