import { ChevronRight } from "lucide-react";
import {
  GRAPH_COORDINATOR_KEY,
  type CallStep,
  type CallableDescriptor,
  type ExecutionProfileSummary,
  type GraphDraft,
  type ProgramDraft,
} from "../../contracts";
import { parseGraphConfigStrict, type StudioEdgeData } from "../../domain";
import { SchemaConfigForm } from "../shared/SchemaConfigForm";
import { EdgeRouteInspector } from "./EdgeRouteInspector";
import { GraphCanvasStage } from "./GraphCanvasStage";
import { ProgramEnvironmentsPanel } from "./ProgramEnvironmentsPanel";
import { StepInspector } from "./StepInspector";
import type { StudioMode } from "./StudioToolbar";
import type { LiveExecutionState } from "./useLiveExecution";

export interface LineageCrumb {
  executionId: string;
  label: string;
  inlineGraph?: GraphDraft;
  pinnedProgramRef?: { programId: string; revision: number };
}

export function buildChildLineageCrumb(
  displayedGraph: GraphDraft | null,
  childId: string,
  stepUid: string,
): LineageCrumb {
  const parentStep = displayedGraph?.steps.find((s) => s.uid === stepUid);
  let inlineGraph: GraphDraft | undefined;
  let pinnedProgramRef: { programId: string; revision: number } | undefined;
  if (parentStep?.binding.kind === "program") {
    if (
      parentStep.binding.inline_coordinator_key === GRAPH_COORDINATOR_KEY &&
      parentStep.binding.inline_config
    ) {
      const parsed = parseGraphConfigStrict(parentStep.binding.inline_config);
      if (parsed.ok) inlineGraph = parsed.graph;
    } else if (parentStep.binding.program_id && parentStep.binding.revision) {
      pinnedProgramRef = {
        programId: parentStep.binding.program_id,
        revision: parentStep.binding.revision,
      };
    }
  }
  return { executionId: childId, label: `${stepUid} (child)`, inlineGraph, pinnedProgramRef };
}

export function EmptyProgramSurface({ onCreate }: { onCreate: () => void }) {
  return (
    <div className="flex flex-1 flex-col items-center justify-center gap-3 p-8 text-center">
      <p className="text-sm text-muted-foreground">
        Create or open a `lumora.graph@1` Program to start authoring in Studio.
      </p>
      <button
        type="button"
        onClick={onCreate}
        className="rounded bg-primary px-3 py-1.5 text-xs font-medium text-primary-foreground"
      >
        Create Graph Program
      </button>
    </div>
  );
}

export function UnreadableDraftSurface({
  error,
  onRepair,
}: {
  error: string | null;
  onRepair: () => void;
}) {
  return (
    <div role="alert" className="flex flex-1 flex-col items-center justify-center gap-3 p-8 text-center">
      <p className="text-xs text-rose-300">
        Stored graph draft failed schema validation: {error ?? "unreadable draft"}
      </p>
      <button
        type="button"
        onClick={onRepair}
        className="rounded border border-border px-3 py-1.5 text-xs text-foreground hover:bg-accent"
      >
        Repair in JSON Draft
      </button>
    </div>
  );
}

interface LiveLineageBarProps {
  breadcrumbs: LineageCrumb[];
  live: LiveExecutionState;
  onSelectBreadcrumb: (index: number) => void;
}

export function LiveLineageBar({ breadcrumbs, live, onSelectBreadcrumb }: LiveLineageBarProps) {
  if (!live.admission && breadcrumbs.length === 0) return null;
  return (
    <nav
      aria-label="Execution lineage"
      className="flex items-center justify-between gap-2 border-b border-border bg-surface/80 px-3 py-1.5 font-mono text-[11px]"
    >
      <div className="flex items-center gap-1">
        {breadcrumbs.map((crumb, idx) => (
          <span key={crumb.executionId} className="inline-flex items-center gap-1">
            {idx > 0 && <ChevronRight className="h-3 w-3 text-muted-foreground" />}
            <button
              type="button"
              onClick={() => onSelectBreadcrumb(idx)}
              className="rounded px-1.5 py-0.5 text-violet-300 hover:bg-accent"
            >
              {crumb.label}
            </button>
          </span>
        ))}
      </div>
      {live.admission && (
        <span
          data-testid="live-pinned-revision-badge"
          className="rounded border border-violet-500/35 bg-violet-500/10 px-2 py-0.5 text-[10px] text-violet-300"
        >
          Pinned @r{live.admission.program_revision} · {live.admission.execution_id} ·{" "}
          {live.admission.principal_id}
        </span>
      )}
    </nav>
  );
}

interface StudioLiveSurfaceProps {
  activeExecutionId: string | null;
  displayedGraph: GraphDraft | null;
  live: LiveExecutionState;
  callables: CallableDescriptor[];
  programs: ProgramDraft[];
  selectedStepUid: string | null;
  selectedEdge: StudioEdgeData | null;
  pendingCallKeys: ReadonlySet<string>;
  onSelectStep: (uid: string | null) => void;
  onSelectEdge: (edge: StudioEdgeData | null) => void;
  onDrillDownChild: (childId: string, label: string) => void;
}

export function StudioLiveSurface({
  activeExecutionId,
  displayedGraph,
  live,
  callables,
  programs,
  selectedStepUid,
  selectedEdge,
  pendingCallKeys,
  onSelectStep,
  onSelectEdge,
  onDrillDownChild,
}: StudioLiveSurfaceProps) {
  if (!activeExecutionId) {
    return (
      <div className="flex flex-1 items-center justify-center p-8 text-xs text-muted-foreground">
        Select or launch an execution to inspect Live Run.
      </div>
    );
  }
  if (live.loadError) {
    return (
      <div role="alert" className="flex flex-1 items-center justify-center p-8 text-xs text-rose-300">
        {live.loadError}
      </div>
    );
  }
  if (!displayedGraph) {
    return (
      <div className="flex flex-1 items-center justify-center p-8 font-mono text-xs text-muted-foreground">
        Loading pinned revision graph for {activeExecutionId}…
      </div>
    );
  }
  return (
    <GraphCanvasStage
      graph={displayedGraph}
      mode="live"
      callables={callables}
      programs={programs}
      selectedStepUid={selectedStepUid}
      selectedEdge={selectedEdge}
      showAddStep={false}
      liveAdmission={live.admission}
      liveStream={live.streamSnapshot}
      liveBudgetScopes={live.budgetScopes}
      liveBudgetError={live.budgetError}
      pendingApprovalCallKeys={pendingCallKeys}
      onChangeGraph={() => {}}
      onSelectStep={onSelectStep}
      onSelectEdge={onSelectEdge}
      onCloseAddStep={() => {}}
      onDrillDownChild={onDrillDownChild}
      onResyncLive={() => void live.resync()}
    />
  );
}

interface PythonProgramSurfaceProps {
  program: ProgramDraft;
  callables: CallableDescriptor[];
}

export function PythonProgramSurface({ program, callables }: PythonProgramSurfaceProps) {
  const pythonDesc = callables.find(
    (c) => c.kind === "program" && c.key === program.coordinator_key,
  );
  return (
    <div className="flex-1 overflow-y-auto p-6">
      <div className="mx-auto max-w-2xl space-y-4">
        <div className="border-b border-border pb-3">
          <span className="font-mono text-[10px] uppercase tracking-wider text-violet-300">
            Installed Python Program (Read-Only Surface)
          </span>
          <h2 className="mt-1 text-base font-medium text-foreground">{program.name}</h2>
          <p className="font-mono text-xs text-muted-foreground">
            {program.coordinator_key} ·{" "}
            {program.latest_revision ? `Published @r${program.latest_revision}` : "Unpublished draft"}
          </p>
        </div>
        {pythonDesc?.kind === "program" ? (
          <SchemaConfigForm
            schema={pythonDesc.config_schema}
            value={program.config}
            onChange={() => {}}
            readOnly
          />
        ) : (
          <pre className="rounded border border-border bg-surface p-3 font-mono text-xs text-muted-foreground">
            {JSON.stringify(program.config, null, 2)}
          </pre>
        )}
      </div>
    </div>
  );
}

interface StudioInspectorAsideProps {
  graph: GraphDraft;
  selectedStep: CallStep | null;
  selectedEdge: StudioEdgeData | null;
  showEnvironments: boolean;
  callables: CallableDescriptor[];
  programs: ProgramDraft[];
  executionProfiles: ExecutionProfileSummary[];
  mode: StudioMode;
  live: LiveExecutionState;
  onChangeGraph: (next: GraphDraft) => void;
  onClearStep: () => void;
  onClearEdge: () => void;
  onCloseEnvironments: () => void;
  onResolveApproval: (
    approvalId: string,
    tokenId: string,
    approved: boolean,
    reason: string,
  ) => Promise<void>;
  onAdoptChildRevision?: (childId: string, targetRev: number) => Promise<void>;
}

export function StudioInspectorAside({
  graph,
  selectedStep,
  selectedEdge,
  showEnvironments,
  callables,
  programs,
  executionProfiles,
  mode,
  live,
  onChangeGraph,
  onClearStep,
  onClearEdge,
  onCloseEnvironments,
  onResolveApproval,
  onAdoptChildRevision,
}: StudioInspectorAsideProps) {
  return (
    <aside
      aria-label="Contextual Inspector"
      className="w-80 shrink-0 overflow-y-auto border-l border-border bg-surface p-3.5"
    >
      {selectedStep ? (
        <StepInspector
          graph={graph}
          step={selectedStep}
          callables={callables}
          programs={programs}
          executionProfiles={executionProfiles}
          mode={mode}
          stepOccurrences={(live.streamSnapshot?.occurrences ?? []).filter((o) =>
            o.occurrence_key.startsWith(`${selectedStep.uid}#`),
          )}
          stepApprovals={live.approvals.filter((a) =>
            a.call_key.startsWith(`${selectedStep.uid}#`),
          )}
          onChangeGraph={onChangeGraph}
          onDeleteStep={onClearStep}
          onResolveApproval={onResolveApproval}
          onAdoptChildRevision={onAdoptChildRevision}
        />
      ) : selectedEdge ? (
        <EdgeRouteInspector
          graph={graph}
          edge={selectedEdge}
          readOnly={mode === "live"}
          onChangeGraph={mode === "live" ? () => {} : onChangeGraph}
          onClose={onClearEdge}
        />
      ) : showEnvironments ? (
        <ProgramEnvironmentsPanel
          graph={graph}
          profiles={executionProfiles}
          readOnly={mode === "live"}
          onChangeGraph={mode === "live" ? () => {} : onChangeGraph}
          onClose={onCloseEnvironments}
        />
      ) : null}
    </aside>
  );
}
