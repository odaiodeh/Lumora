import dagre from "@dagrejs/dagre";
import type { GraphDraft } from "../contracts";

export interface NodePosition {
  x: number;
  y: number;
}

const NODE_WIDTH = 248;
const NODE_HEIGHT = 92;

export function collectLogicalEdges(graph: GraphDraft): Array<{ source: string; target: string }> {
  const pairs: Array<{ source: string; target: string }> = [];
  for (const edge of graph.edges) {
    pairs.push({ source: edge.source, target: edge.target });
  }
  for (const [source, route] of Object.entries(graph.routes)) {
    if (route.kind === "match") {
      for (const c of route.cases) {
        for (const target of c.targets) pairs.push({ source, target });
      }
      for (const target of route.default_targets) pairs.push({ source, target });
    } else {
      for (const rule of route.rules) {
        for (const target of rule.targets) pairs.push({ source, target });
      }
      for (const target of route.default_targets) pairs.push({ source, target });
    }
  }
  return pairs;
}

export function computeDagreLayout(
  graph: GraphDraft,
  direction: "LR" | "TB" = "LR",
): Record<string, NodePosition> {
  const g = new dagre.graphlib.Graph();
  g.setDefaultEdgeLabel(() => ({}));
  g.setGraph({ rankdir: direction, nodesep: 56, ranksep: 112, marginx: 40, marginy: 40 });

  const stepIds = new Set(graph.steps.map((s) => s.uid));
  for (const step of graph.steps) {
    g.setNode(step.uid, { width: NODE_WIDTH, height: NODE_HEIGHT });
  }
  for (const edge of collectLogicalEdges(graph)) {
    if (stepIds.has(edge.source) && stepIds.has(edge.target) && edge.source !== edge.target) {
      g.setEdge(edge.source, edge.target);
    }
  }

  dagre.layout(g);
  const positions: Record<string, NodePosition> = {};
  for (const step of graph.steps) {
    const node = g.node(step.uid) as { x: number; y: number } | undefined;
    positions[step.uid] = node
      ? { x: Math.round(node.x - NODE_WIDTH / 2), y: Math.round(node.y - NODE_HEIGHT / 2) }
      : { x: 80, y: 80 };
  }
  return positions;
}
