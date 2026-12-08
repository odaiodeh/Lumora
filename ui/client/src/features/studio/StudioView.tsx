import { useCallback, useEffect, useMemo, useState } from "react";
import {
  GRAPH_COORDINATOR_KEY,
  type AdmissionSummary,
  type CallableDescriptor,
  type DriftReport,
  type ExecutionProfileSummary,
  type GraphDraft,
  type ProgramDraft,
} from "../../contracts";
import {
  applyNodePositions,
  computeDagreLayout,
  createEmptyGraphDraft,
  parseGraphConfigStrict,
  serializeGraphDraft,
  type StudioEdgeData,
} from "../../domain";
import { useControlPlane } from "../shared/ControlPlaneContext";
import { GraphCanvasStage } from "./GraphCanvasStage";
import { JsonDraftPane } from "./JsonDraftPane";
import { LiveStreamStrip } from "./LiveStreamStrip";
import { RunLaunchDialog } from "./RunLaunchDialog";
import {
  buildChildLineageCrumb,
  EmptyProgramSurface,
  LiveLineageBar,
  PythonProgramSurface,
  StudioInspectorAside,
  StudioLiveSurface,
  UnreadableDraftSurface,
  type LineageCrumb,
} from "./StudioLiveSurface";
import { StudioToolbar, type StudioMode } from "./StudioToolbar";
import { useLiveExecution } from "./useLiveExecution";

interface StudioViewProps {
  programs: ProgramDraft[];
  callables: CallableDescriptor[];
  admissions: AdmissionSummary[];
  selectedProgramId: string | null;
  selectedExecutionId: string | null;
  mode: StudioMode;
  onSelectProgram: (programId: string) => void;
  onSelectExecution: (executionId: string) => void;
  onModeChange: (mode: StudioMode) => void;
  onRefreshAll: () => Promise<void>;
}

export function StudioView({
  programs,
  callables,
  admissions,
  selectedProgramId,
  selectedExecutionId,
  mode,
  onSelectProgram,
  onSelectExecution,
  onModeChange,
  onRefreshAll,
}: StudioViewProps) {
  const { client } = useControlPlane();
  const selectedProgram = useMemo(
    () => programs.find((p) => p.program_id === selectedProgramId) ?? programs[0] ?? null,
    [programs, selectedProgramId],
  );
  const isGraphProgram = selectedProgram?.coordinator_key === GRAPH_COORDINATOR_KEY;

  const [graph, setGraph] = useState<GraphDraft | null>(null);
  const [jsonText, setJsonText] = useState("{}");
  const [jsonError, setJsonError] = useState<string | null>(null);
  const [dirty, setDirty] = useState(false);
  const [saving, setSaving] = useState(false);
  const [statusBanner, setStatusBanner] = useState<string | null>(null);
  const [drift, setDrift] = useState<DriftReport | null>(null);
  const [showAddStep, setShowAddStep] = useState(false);
  const [showEnvironments, setShowEnvironments] = useState(false);
  const [showRunDialog, setShowRunDialog] = useState(false);
  const [executionProfiles, setExecutionProfiles] = useState<ExecutionProfileSummary[]>([]);
  const [selectedStepUid, setSelectedStepUid] = useState<string | null>(null);
  const [selectedEdge, setSelectedEdge] = useState<StudioEdgeData | null>(null);
  const [breadcrumbs, setBreadcrumbs] = useState<LineageCrumb[]>([]);

  useEffect(() => {
    let active = true;
    void client.listExecutionProfiles().then(
      (res) => { if (active) setExecutionProfiles(res.profiles); },
      () => { if (active) setExecutionProfiles([]); },
    );
    return () => { active = false; };
  }, [client]);

  const topCrumb = breadcrumbs.length > 0 ? breadcrumbs[breadcrumbs.length - 1] : undefined;
  const activeExecutionId = topCrumb ? topCrumb.executionId : selectedExecutionId;
  const live = useLiveExecution(
    activeExecutionId,
    mode === "live",
    topCrumb
      ? { inlineGraph: topCrumb.inlineGraph, pinnedProgramRef: topCrumb.pinnedProgramRef }
      : undefined,
  );

  useEffect(() => {
    if (!selectedProgram) {
      setGraph(null);
      setJsonText("{}");
      setJsonError(null);
      return;
    }
    if (selectedProgram.coordinator_key === GRAPH_COORDINATOR_KEY) {
      const strict = parseGraphConfigStrict(selectedProgram.config);
      if (strict.ok) {
        setGraph(strict.graph);
        setJsonText(JSON.stringify(serializeGraphDraft(strict.graph), null, 2));
        setJsonError(null);
      } else {
        setGraph(null);
        setJsonText(strict.rawText);
        setJsonError(strict.error);
        onModeChange("json");
      }
    } else {
      setGraph(null);
      setJsonError(null);
    }
    setDirty(false);
    setSelectedStepUid(null);
    setSelectedEdge(null);
  }, [selectedProgram?.program_id, selectedProgram?.version, selectedProgram?.coordinator_key]);

  useEffect(() => {
    if (!selectedProgram?.latest_revision) { setDrift(null); return; }
    let active = true;
    void client.getDrift(selectedProgram.program_id, selectedProgram.latest_revision).then(
      (report) => { if (active) setDrift(report); },
      () => { if (active) setDrift(null); },
    );
    return () => { active = false; };
  }, [client, selectedProgram?.program_id, selectedProgram?.latest_revision, selectedProgram?.version]);

  useEffect(() => {
    setBreadcrumbs([]); setSelectedStepUid(null); setSelectedEdge(null);
  }, [selectedExecutionId]);

  const updateGraph = useCallback((next: GraphDraft) => {
    if (mode === "live" || jsonError !== null) return;
    setGraph(next);
    setJsonText(JSON.stringify(serializeGraphDraft(next), null, 2));
    setDirty(true);
  }, [mode, jsonError]);

  const handleCreateGraphProgram = async (): Promise<void> => {
    const created = await client.createProgram({
      name: `Graph Program ${programs.length + 1}`,
      coordinator_key: GRAPH_COORDINATOR_KEY,
      config: serializeGraphDraft(createEmptyGraphDraft()),
    });
    await onRefreshAll();
    onSelectProgram(created.program_id);
    onModeChange("design");
    setStatusBanner(`Created ${created.name}`);
  };

  const handleSave = async (): Promise<void> => {
    if (!selectedProgram || graph === null || jsonError !== null) {
      setStatusBanner("Fix JSON Draft validation errors before saving");
      return;
    }
    setSaving(true); setStatusBanner(null);
    try {
      await client.updateProgram(selectedProgram.program_id, {
        config: serializeGraphDraft(graph), expected_version: selectedProgram.version,
      });
      setDirty(false);
      await onRefreshAll();
      setStatusBanner("Draft saved");
    } catch (err) {
      setStatusBanner(err instanceof Error ? err.message : "Save failed");
    } finally { setSaving(false); }
  };

  const handlePublish = async (republish: boolean): Promise<void> => {
    if (!selectedProgram) return;
    if (isGraphProgram && (graph === null || jsonError !== null)) {
      setStatusBanner("Fix JSON Draft validation errors before publishing");
      return;
    }
    setStatusBanner(null);
    try {
      if (dirty && isGraphProgram && graph !== null) {
        await client.updateProgram(selectedProgram.program_id, {
          config: serializeGraphDraft(graph), expected_version: selectedProgram.version,
        });
        setDirty(false);
      }
      const rev = republish
        ? await client.republishProgram(selectedProgram.program_id)
        : await client.publishProgram(selectedProgram.program_id);
      await onRefreshAll();
      setStatusBanner(`Published @r${rev.revision}`);
    } catch (err) {
      setStatusBanner(err instanceof Error ? err.message : "Publish failed");
    }
  };

  const activeLiveGraph = topCrumb?.inlineGraph ?? live.liveGraph;
  const displayedGraph = mode === "live" ? activeLiveGraph : graph;
  const pendingCallKeys = useMemo(
    () => new Set(live.approvals.filter((a) => a.status === "pending").map((a) => a.call_key)),
    [live.approvals],
  );
  const selectedStep = displayedGraph?.steps.find((s) => s.uid === selectedStepUid) ?? null;

  const handleDrillDownChild = (childId: string, stepUid: string): void => {
    const childCrumb = buildChildLineageCrumb(displayedGraph, childId, stepUid);
    setSelectedStepUid(null);
    setSelectedEdge(null);
    setBreadcrumbs((prev) => [
      ...(prev.length === 0 && activeExecutionId
        ? [{ executionId: activeExecutionId, label: live.pinnedRevision?.name ?? selectedProgram?.name ?? "root" }]
        : prev),
      childCrumb,
    ]);
  };

  return (
    <div className="flex h-full flex-col overflow-hidden bg-background">
      <StudioToolbar
        programs={programs}
        selectedProgram={selectedProgram}
        admissions={admissions}
        selectedExecutionId={selectedExecutionId}
        mode={mode}
        isGraphProgram={isGraphProgram}
        dirty={dirty}
        saving={saving}
        hasJsonError={jsonError !== null || (isGraphProgram && graph === null)}
        environmentCount={Object.keys(graph?.environments ?? {}).length}
        showEnvironments={showEnvironments}
        drift={drift}
        onSelectProgram={onSelectProgram}
        onSelectExecution={onSelectExecution}
        onCreateGraphProgram={() => void handleCreateGraphProgram()}
        onModeChange={onModeChange}
        onToggleAddStep={() => setShowAddStep((v) => !v)}
        onToggleEnvironments={() => {
          setSelectedStepUid(null);
          setSelectedEdge(null);
          setShowEnvironments((v) => !v);
        }}
        onAutoLayout={() => {
          if (graph !== null && jsonError === null) {
            updateGraph(applyNodePositions(graph, computeDagreLayout(graph)));
          }
        }}
        onSave={() => void handleSave()}
        onPublish={() => void handlePublish(false)}
        onRepublish={() => void handlePublish(true)}
        onOpenRun={() => setShowRunDialog(true)}
      />

      {statusBanner && (
        <div
          role="status"
          className="flex items-center justify-between border-b border-border bg-surface px-3 py-1.5 font-mono text-[11px] text-foreground"
        >
          <span>{statusBanner}</span>
          <button
            type="button"
            onClick={() => setStatusBanner(null)}
            className="text-muted-foreground hover:text-foreground"
          >
            dismiss
          </button>
        </div>
      )}

      {mode === "live" && (
        <LiveLineageBar
          breadcrumbs={breadcrumbs}
          live={live}
          onSelectBreadcrumb={(idx) => setBreadcrumbs((prev) => prev.slice(0, idx + 1))}
        />
      )}

      <div className="relative flex flex-1 overflow-hidden">
        {mode === "live" ? (
          <StudioLiveSurface
            activeExecutionId={activeExecutionId}
            displayedGraph={displayedGraph}
            live={live}
            callables={callables}
            programs={programs}
            selectedStepUid={selectedStepUid}
            selectedEdge={selectedEdge}
            pendingCallKeys={pendingCallKeys}
            onSelectStep={setSelectedStepUid}
            onSelectEdge={setSelectedEdge}
            onDrillDownChild={handleDrillDownChild}
          />
        ) : !selectedProgram ? (
          <EmptyProgramSurface onCreate={() => void handleCreateGraphProgram()} />
        ) : !isGraphProgram ? (
          <PythonProgramSurface program={selectedProgram} callables={callables} />
        ) : mode === "json" ? (
          <JsonDraftPane
            jsonText={jsonText}
            jsonError={jsonError}
            onChangeText={setJsonText}
            onValidGraph={(parsedGraph) => {
              setGraph(parsedGraph);
              setJsonError(null);
              setDirty(true);
            }}
            onError={setJsonError}
          />
        ) : graph === null ? (
          <UnreadableDraftSurface error={jsonError} onRepair={() => onModeChange("json")} />
        ) : (
          <GraphCanvasStage
            graph={graph}
            mode="design"
            callables={callables}
            programs={programs}
            selectedStepUid={selectedStepUid}
            selectedEdge={selectedEdge}
            showAddStep={showAddStep}
            liveAdmission={null}
            liveStream={null}
            liveBudgetScopes={[]}
            pendingApprovalCallKeys={pendingCallKeys}
            onChangeGraph={updateGraph}
            onSelectStep={setSelectedStepUid}
            onSelectEdge={setSelectedEdge}
            onCloseAddStep={() => setShowAddStep(false)}
            onDrillDownChild={handleDrillDownChild}
            onResyncLive={() => void live.resync()}
          />
        )}

        {displayedGraph && (selectedStep || selectedEdge || showEnvironments) && mode !== "json" && (
          <StudioInspectorAside
            graph={displayedGraph}
            selectedStep={selectedStep}
            selectedEdge={selectedEdge}
            showEnvironments={showEnvironments}
            callables={callables}
            programs={programs}
            executionProfiles={executionProfiles}
            mode={mode}
            live={live}
            onChangeGraph={mode === "live" ? () => {} : updateGraph}
            onClearStep={() => setSelectedStepUid(null)}
            onClearEdge={() => setSelectedEdge(null)}
            onCloseEnvironments={() => setShowEnvironments(false)}
            onResolveApproval={async (approvalId, tokenId, approved, reason) => {
              if (!activeExecutionId) return;
              await client.resolveExecutionApproval(activeExecutionId, approvalId, {
                approved,
                reason,
                token_id: tokenId,
              });
              await live.refreshApprovals();
              await onRefreshAll();
            }}
            onAdoptChildRevision={
              selectedProgram
                ? async (childId, targetRev) => {
                    await client.adoptChildRevision(selectedProgram.program_id, childId, targetRev);
                    await onRefreshAll();
                  }
                : undefined
            }
          />
        )}
      </div>

      {mode === "live" && <LiveStreamStrip frames={live.streamSnapshot?.frames ?? []} />}

      {showRunDialog && selectedProgram && (
        <RunLaunchDialog
          program={selectedProgram}
          onLaunched={async (executionId) => {
            setShowRunDialog(false);
            await onRefreshAll();
            onSelectExecution(executionId);
            onModeChange("live");
          }}
          onClose={() => setShowRunDialog(false)}
        />
      )}
    </div>
  );
}
