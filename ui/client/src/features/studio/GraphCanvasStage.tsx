import { useCallback, useMemo } from "react";
import {
  Background,
  BackgroundVariant,
  Controls,
  ReactFlow,
  type Connection,
  type Edge,
  type Node,
  type NodeChange,
} from "@xyflow/react";
import "@xyflow/react/dist/style.css";
import { AlertCircle } from "lucide-react";
import type {
  AdmissionRecord,
  BudgetScopeSnapshot,
  CallableDescriptor,
  GraphDraft,
  ProgramDraft,
} from "../../contracts";
import {
  applyNodePositions,
  graphToFlowElements,
  mutateGraphAddStep,
  mutateGraphConnectEdge,
  validateGraphSemantics,
  type NodePosition,
  type StudioEdgeData,
} from "../../domain";
import type { ExecutionStreamSnapshot } from "../../ports";
import { AddStepPopover } from "./AddStepPopover";
import { BudgetHud } from "./BudgetHud";
import { CallStepNode } from "./CallStepNode";
import { RouteEdge } from "./RouteEdge";
import type { StudioMode } from "./StudioToolbar";

const NODE_TYPES = { callStep: CallStepNode };
const EDGE_TYPES = { routeEdge: RouteEdge };

interface GraphCanvasStageProps {
  graph: GraphDraft;
  mode: StudioMode;
  callables: CallableDescriptor[];
  programs: ProgramDraft[];
  selectedStepUid: string | null;
  selectedEdge: StudioEdgeData | null;
  showAddStep: boolean;
  liveAdmission: AdmissionRecord | null;
  liveStream: ExecutionStreamSnapshot | null;
  liveBudgetScopes: BudgetScopeSnapshot[];
  liveBudgetError?: string | null;
  pendingApprovalCallKeys: ReadonlySet<string>;
  onChangeGraph: (next: GraphDraft) => void;
  onSelectStep: (uid: string | null) => void;
  onSelectEdge: (edge: StudioEdgeData | null) => void;
  onCloseAddStep: () => void;
  onDrillDownChild: (childExecutionId: string, label: string) => void;
  onResyncLive: () => void;
}

export function GraphCanvasStage({
  graph,
  mode,
  callables,
  programs,
  selectedStepUid,
  selectedEdge,
  showAddStep,
  liveAdmission,
  liveStream,
  liveBudgetScopes,
  liveBudgetError = null,
  pendingApprovalCallKeys,
  onChangeGraph,
  onSelectStep,
  onSelectEdge,
  onCloseAddStep,
  onDrillDownChild,
  onResyncLive,
}: GraphCanvasStageProps) {
  const flow = useMemo(() => {
    const built = graphToFlowElements(
      graph,
      callables,
      mode === "live" ? (liveStream?.occurrences ?? []) : [],
      pendingApprovalCallKeys,
    );
    return {
      nodes: built.nodes.map((n) => ({
        ...n,
        selected: n.id === selectedStepUid,
        data: { ...n.data, onDrillDownChild },
      })),
      edges: built.edges.map((e) => ({
        ...e,
        data: {
          ...e.data,
          onSelectEdge: (edgeData: StudioEdgeData) => {
            onSelectEdge(edgeData);
            onSelectStep(null);
          },
        },
        selected:
          selectedEdge !== null &&
          selectedEdge.sourceUid === e.data.sourceUid &&
          selectedEdge.targetUid === e.data.targetUid &&
          selectedEdge.edgeKind === e.data.edgeKind,
      })),
    };
  }, [
    graph,
    callables,
    mode,
    liveStream?.occurrences,
    pendingApprovalCallKeys,
    selectedStepUid,
    selectedEdge,
    onDrillDownChild,
    onSelectEdge,
    onSelectStep,
  ]);

  const handleNodesChange = useCallback(
    (changes: NodeChange[]) => {
      const moved: Record<string, NodePosition> = {};
      for (const ch of changes) {
        if (ch.type === "position" && ch.position && !ch.dragging) {
          moved[ch.id] = { x: Math.round(ch.position.x), y: Math.round(ch.position.y) };
        }
      }
      if (Object.keys(moved).length > 0) {
        onChangeGraph(applyNodePositions(graph, moved));
      }
    },
    [graph, onChangeGraph],
  );

  const handleConnect = useCallback(
    (conn: Connection) => {
      if (mode !== "design" || !conn.source || !conn.target) return;
      onChangeGraph(mutateGraphConnectEdge(graph, conn.source, conn.target));
    },
    [graph, mode, onChangeGraph],
  );

  const validationIssues = useMemo(() => validateGraphSemantics(graph), [graph]);

  return (
    <div className="relative flex-1" data-testid="studio-canvas">
      <ReactFlow
        nodes={flow.nodes as Node[]}
        edges={flow.edges as Edge[]}
        nodeTypes={NODE_TYPES}
        edgeTypes={EDGE_TYPES}
        onNodesChange={handleNodesChange}
        onConnect={handleConnect}
        onNodeClick={(_e, node) => {
          onSelectStep(node.id);
          onSelectEdge(null);
        }}
        onEdgeClick={(_e, edge) => {
          onSelectEdge((edge.data as StudioEdgeData) ?? null);
          onSelectStep(null);
        }}
        onPaneClick={() => {
          onSelectStep(null);
          onSelectEdge(null);
        }}
        fitView
        proOptions={{ hideAttribution: true }}
      >
        <Background
          variant={BackgroundVariant.Dots}
          gap={20}
          size={1}
          color="rgba(161, 161, 170, 0.2)"
        />
        <Controls position="bottom-left" />
      </ReactFlow>

      {showAddStep && mode === "design" && (
        <div className="absolute left-4 top-4 z-30">
          <AddStepPopover
            callables={callables}
            programs={programs}
            existingUids={graph.steps.map((s) => s.uid)}
            onAdd={(step) => {
              onChangeGraph(mutateGraphAddStep(graph, step));
              onSelectStep(step.uid);
              onSelectEdge(null);
            }}
            onClose={onCloseAddStep}
          />
        </div>
      )}

      {mode === "design" && validationIssues.length > 0 && (
        <div className="pointer-events-none absolute bottom-3 left-14 z-20 flex flex-wrap gap-1.5">
          {validationIssues.slice(0, 3).map((issue, idx) => (
            <span
              key={idx}
              className={`inline-flex items-center gap-1 rounded border px-2 py-0.5 font-mono text-[10px] ${
                issue.severity === "error"
                  ? "border-rose-500/40 bg-background/95 text-rose-300"
                  : "border-amber-500/40 bg-background/95 text-amber-300"
              }`}
            >
              <AlertCircle className="h-3 w-3" />
              {issue.message}
            </span>
          ))}
        </div>
      )}

      {mode === "live" && (
        <div className="absolute left-3 top-3 z-20">
          <BudgetHud
            admission={liveAdmission}
            scopes={liveBudgetScopes}
            budgetError={liveBudgetError}
            connectionState={liveStream?.connectionState ?? "idle"}
            cursor={liveStream?.cursor ?? 0}
            occurrenceCursor={liveStream?.occurrenceCursor ?? 0}
            lastError={liveStream?.lastError ?? null}
            onResync={onResyncLive}
          />
        </div>
      )}
    </div>
  );
}
