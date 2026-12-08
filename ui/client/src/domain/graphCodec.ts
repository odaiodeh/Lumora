import {
  graphDraftSchema,
  type CallStep,
  type CallableDescriptor,
  type Effects,
  type GraphDraft,
  type JsonObject,
  type Mediation,
  type StepOccurrence,
  type StepOccurrenceStatus,
} from "../contracts";
import { groupOccurrencesByStep, parseOccurrenceKey } from "./formatters";
import { computeDagreLayout, type NodePosition } from "./graphLayout";
import { detectLoopBackEdges } from "./graphMutations";

export type StepVisualKind = "OP" | "PROGRAM" | "REVIEW";
export type StudioEdgeKind = "edge" | "match" | "rule" | "loop";

export interface StudioNodeData {
  uid: string;
  kind: StepVisualKind;
  targetLabel: string;
  targetKey: string;
  isEntry: boolean;
  effects?: Effects;
  mediation?: Mediation;
  environment?: string | null;
  pinnedRevision?: number | null;
  isInline?: boolean;
  visitCount: number;
  latestOccurrenceKey: string | null;
  liveStatus: StepOccurrenceStatus | null;
  childExecutionId: string | null;
  hasPendingApproval: boolean;
  [key: string]: unknown;
}

export interface StudioFlowNode {
  id: string;
  type: "callStep";
  position: NodePosition;
  data: StudioNodeData;
}

export interface StudioEdgeData {
  edgeKind: StudioEdgeKind;
  sourceUid: string;
  targetUid: string;
  label: string;
  routeKind?: "match" | "rule";
  clauseIndex?: number;
  isDefault?: boolean;
  isLoopBackEdge: boolean;
  maxStepsGuard?: number;
  [key: string]: unknown;
}

export interface StudioFlowEdge {
  id: string;
  source: string;
  target: string;
  type: "routeEdge";
  animated: boolean;
  data: StudioEdgeData;
}

export function createEmptyGraphDraft(): GraphDraft {
  return {
    entry_steps: [],
    steps: [],
    edges: [],
    routes: {},
    channels: [],
    environments: {},
    output_mapping: {},
    max_steps: 200,
    inline_value_threshold_bytes: 32768,
    layout: { positions: {}, viewport: {} },
  };
}

export function parseGraphDraft(config: JsonObject): GraphDraft {
  const parsed = graphDraftSchema.safeParse(config);
  return parsed.success ? parsed.data : createEmptyGraphDraft();
}

export function parseGraphConfigStrict(
  config: JsonObject,
): { ok: true; graph: GraphDraft } | { ok: false; error: string; rawText: string } {
  const parsed = graphDraftSchema.safeParse(config);
  if (parsed.success) {
    return { ok: true, graph: parsed.data };
  }
  const first = parsed.error.issues[0];
  const loc = first?.path.join(".") || "root";
  return {
    ok: false,
    error: `${loc}: ${first?.message ?? "Invalid lumora.graph@1 schema"}`,
    rawText: JSON.stringify(config, null, 2),
  };
}

export function serializeGraphDraft(graph: GraphDraft): JsonObject {
  const payload: JsonObject = {
    entry_steps: graph.entry_steps,
    steps: graph.steps as unknown as JsonObject[],
    edges: graph.edges as unknown as JsonObject[],
    routes: graph.routes as unknown as JsonObject,
    channels: graph.channels as unknown as JsonObject[],
    environments: graph.environments as unknown as JsonObject,
    output_mapping: graph.output_mapping,
    max_steps: graph.max_steps,
    inline_value_threshold_bytes: graph.inline_value_threshold_bytes,
  };
  if (graph.layout) {
    payload.layout = graph.layout as unknown as JsonObject;
  }
  return payload;
}

export function parseGraphJsonText(
  rawText: string,
): { ok: true; graph: GraphDraft } | { ok: false; error: string } {
  let decoded: unknown;
  try {
    decoded = JSON.parse(rawText);
  } catch (err) {
    return { ok: false, error: err instanceof Error ? err.message : "Invalid JSON" };
  }
  const result = graphDraftSchema.safeParse(decoded);
  if (!result.success) {
    const first = result.error.issues[0];
    const loc = first?.path.join(".") || "root";
    return { ok: false, error: `${loc}: ${first?.message ?? "Invalid lumora.graph@1 schema"}` };
  }
  return { ok: true, graph: result.data };
}

export function classifyStepKind(
  step: CallStep,
  callables: readonly CallableDescriptor[],
): StepVisualKind {
  if (step.binding.kind === "program") {
    const key = step.binding.inline_coordinator_key ?? "";
    return key.includes("review") ? "REVIEW" : "PROGRAM";
  }
  const opKey = step.binding.operation_key;
  if (opKey.includes("review")) return "REVIEW";
  const matched = callables.find((c) => c.kind === "operation" && c.key === opKey);
  if (matched && matched.tags.some((t) => t.toLowerCase().includes("review"))) {
    return "REVIEW";
  }
  return "OP";
}

function buildRouteEdges(graph: GraphDraft, backEdges: ReadonlySet<string>): StudioFlowEdge[] {
  const edges: StudioFlowEdge[] = [];
  for (const [sourceUid, route] of Object.entries(graph.routes)) {
    if (route.kind === "match") {
      route.cases.forEach((c, idx) => {
        for (const targetUid of c.targets) {
          const isLoop = backEdges.has(`${sourceUid}->${targetUid}`);
          edges.push({
            id: `match:${sourceUid}:${idx}->${targetUid}`,
            source: sourceUid,
            target: targetUid,
            type: "routeEdge",
            animated: isLoop,
            data: {
              edgeKind: isLoop ? "loop" : "match",
              sourceUid,
              targetUid,
              label: `== ${JSON.stringify(c.equals)}`,
              routeKind: "match",
              clauseIndex: idx,
              isLoopBackEdge: isLoop,
              maxStepsGuard: isLoop ? graph.max_steps : undefined,
            },
          });
        }
      });
      for (const targetUid of route.default_targets) {
        const isLoop = backEdges.has(`${sourceUid}->${targetUid}`);
        edges.push({
          id: `match:${sourceUid}:default->${targetUid}`,
          source: sourceUid,
          target: targetUid,
          type: "routeEdge",
          animated: isLoop,
          data: {
            edgeKind: isLoop ? "loop" : "match",
            sourceUid,
            targetUid,
            label: "else",
            routeKind: "match",
            isDefault: true,
            isLoopBackEdge: isLoop,
            maxStepsGuard: isLoop ? graph.max_steps : undefined,
          },
        });
      }
      continue;
    }

    route.rules.forEach((rule, idx) => {
      for (const targetUid of rule.targets) {
        const isLoop = backEdges.has(`${sourceUid}->${targetUid}`);
        const valSuffix =
          rule.op === "exists" || rule.op === "truthy" || rule.op === "falsy"
            ? ""
            : ` ${JSON.stringify(rule.value ?? null)}`;
        edges.push({
          id: `rule:${sourceUid}:${idx}->${targetUid}`,
          source: sourceUid,
          target: targetUid,
          type: "routeEdge",
          animated: isLoop,
          data: {
            edgeKind: isLoop ? "loop" : "rule",
            sourceUid,
            targetUid,
            label: `${rule.path} ${rule.op}${valSuffix}${isLoop ? ` · ≤${graph.max_steps}` : ""}`,
            routeKind: "rule",
            clauseIndex: idx,
            isLoopBackEdge: isLoop,
            maxStepsGuard: isLoop ? graph.max_steps : undefined,
          },
        });
      }
    });
    for (const targetUid of route.default_targets) {
      const isLoop = backEdges.has(`${sourceUid}->${targetUid}`);
      edges.push({
        id: `rule:${sourceUid}:default->${targetUid}`,
        source: sourceUid,
        target: targetUid,
        type: "routeEdge",
        animated: isLoop,
        data: {
          edgeKind: isLoop ? "loop" : "rule",
          sourceUid,
          targetUid,
          label: "else",
          routeKind: "rule",
          isDefault: true,
          isLoopBackEdge: isLoop,
          maxStepsGuard: isLoop ? graph.max_steps : undefined,
        },
      });
    }
  }
  return edges;
}

export function graphToFlowElements(
  graph: GraphDraft,
  callables: readonly CallableDescriptor[],
  occurrences: readonly StepOccurrence[] = [],
  pendingApprovalCallKeys: ReadonlySet<string> = new Set(),
): { nodes: StudioFlowNode[]; edges: StudioFlowEdge[] } {
  const computedPositions = computeDagreLayout(graph);
  const savedPositions = graph.layout?.positions ?? {};
  const byStep = groupOccurrencesByStep(occurrences);
  const entrySet = new Set(graph.entry_steps);
  const backEdges = detectLoopBackEdges(graph);

  const nodes: StudioFlowNode[] = graph.steps.map((step) => {
    const kind = classifyStepKind(step, callables);
    const position = savedPositions[step.uid] ?? computedPositions[step.uid] ?? { x: 80, y: 80 };
    const opKey = step.binding.kind === "operation" ? step.binding.operation_key : null;
    const opDesc = opKey
      ? callables.find((c) => c.kind === "operation" && c.key === opKey)
      : undefined;
    const stepOccs = byStep.get(step.uid) ?? [];
    const latest = stepOccs.length > 0 ? stepOccs[stepOccs.length - 1]! : null;
    const maxVisit = stepOccs.reduce(
      (max, item) => Math.max(max, parseOccurrenceKey(item.occurrence_key).visit),
      0,
    );
    const hasPendingApproval = stepOccs.some((occ) => pendingApprovalCallKeys.has(occ.call_key));
    const targetKey =
      step.binding.kind === "operation"
        ? step.binding.operation_key
        : step.binding.inline_coordinator_key ??
          (step.binding.program_id ? `program:${step.binding.program_id.slice(0, 8)}` : "program");
    const targetLabel =
      step.binding.kind === "operation"
        ? opDesc?.title || step.binding.operation_key
        : step.binding.inline_coordinator_key
          ? `Inline · ${step.binding.inline_coordinator_key}`
          : `Pinned @r${step.binding.revision ?? "?"}`;

    return {
      id: step.uid,
      type: "callStep",
      position,
      data: {
        uid: step.uid,
        kind,
        targetLabel,
        targetKey,
        isEntry: entrySet.has(step.uid),
        effects: opDesc?.kind === "operation" ? opDesc.effects : undefined,
        mediation: opDesc?.kind === "operation" ? opDesc.mediation : undefined,
        environment: step.binding.kind === "operation" ? step.binding.environment ?? null : null,
        pinnedRevision: step.binding.kind === "program" ? step.binding.revision ?? null : null,
        isInline:
          step.binding.kind === "program" ? Boolean(step.binding.inline_coordinator_key) : false,
        visitCount: maxVisit,
        latestOccurrenceKey: latest?.occurrence_key ?? null,
        liveStatus: latest?.status ?? null,
        childExecutionId: latest?.child_execution_id ?? null,
        hasPendingApproval,
      },
    };
  });

  const plainEdges: StudioFlowEdge[] = graph.edges.map((edge) => {
    const isLoop = backEdges.has(`${edge.source}->${edge.target}`);
    return {
      id: `edge:${edge.source}->${edge.target}`,
      source: edge.source,
      target: edge.target,
      type: "routeEdge",
      animated: isLoop,
      data: {
        edgeKind: isLoop ? "loop" : "edge",
        sourceUid: edge.source,
        targetUid: edge.target,
        label: isLoop ? `loop <= ${graph.max_steps}` : "",
        isLoopBackEdge: isLoop,
        maxStepsGuard: isLoop ? graph.max_steps : undefined,
      },
    };
  });

  return { nodes, edges: [...plainEdges, ...buildRouteEdges(graph, backEdges)] };
}
