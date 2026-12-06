import { useState } from "react";
import { ArrowUpRight, Play, Plus, Trash2 } from "lucide-react";
import {
  GRAPH_COORDINATOR_KEY,
  type CallableDescriptor,
  type ProgramDraft,
} from "../../contracts";
import {
  buildDefaultConfigFromSchema,
  createEmptyGraphDraft,
  serializeGraphDraft,
} from "../../domain";
import { useControlPlane } from "../shared/ControlPlaneContext";
import { RunLaunchDialog } from "../studio/RunLaunchDialog";

interface ProgramsTabProps {
  programs: ProgramDraft[];
  callables: CallableDescriptor[];
  onOpenInStudio: (programId: string) => void;
  onLaunchedExecution: (programId: string, executionId: string) => void;
  onRefresh: () => Promise<void>;
}

export function ProgramsTab({
  programs,
  callables,
  onOpenInStudio,
  onLaunchedExecution,
  onRefresh,
}: ProgramsTabProps) {
  const { client } = useControlPlane();
  const [name, setName] = useState("");
  const [coordinatorKey, setCoordinatorKey] = useState<string>(GRAPH_COORDINATOR_KEY);
  const [creating, setCreating] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [runTarget, setRunTarget] = useState<ProgramDraft | null>(null);

  const installedCoordinators = callables.filter((c) => c.kind === "program");

  const handleCreate = async (): Promise<void> => {
    const trimmed = name.trim();
    if (!trimmed) {
      setError("Program name is required");
      return;
    }
    setCreating(true);
    setError(null);
    try {
      const desc = installedCoordinators.find((c) => c.key === coordinatorKey);
      const config =
        coordinatorKey === GRAPH_COORDINATOR_KEY
          ? serializeGraphDraft(createEmptyGraphDraft())
          : desc
            ? buildDefaultConfigFromSchema(desc.config_schema)
            : {};
      const created = await client.createProgram({
        name: trimmed,
        coordinator_key: coordinatorKey,
        config,
      });
      setName("");
      await onRefresh();
      onOpenInStudio(created.program_id);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to create program");
    } finally {
      setCreating(false);
    }
  };

  return (
    <div className="space-y-6">
      <div className="flex flex-wrap items-end gap-2 border-b border-border pb-4">
        <div className="space-y-1">
          <label htmlFor="lib-prog-name" className="text-[11px] font-medium text-foreground">
            New Program Name
          </label>
          <input
            id="lib-prog-name"
            type="text"
            placeholder="e.g. ADLC Release Pipeline"
            value={name}
            onChange={(e) => setName(e.target.value)}
            className="w-60 rounded border border-border bg-background px-2.5 py-1.5 text-xs text-foreground focus:border-primary focus:outline-none"
          />
        </div>
        <div className="space-y-1">
          <label htmlFor="lib-prog-coord" className="text-[11px] font-medium text-foreground">
            Coordinator
          </label>
          <select
            id="lib-prog-coord"
            value={coordinatorKey}
            onChange={(e) => setCoordinatorKey(e.target.value)}
            className="rounded border border-border bg-background px-2.5 py-1.5 font-mono text-xs text-foreground focus:border-primary focus:outline-none"
          >
            <option value={GRAPH_COORDINATOR_KEY}>lumora.graph@1 (Visual Graph)</option>
            {installedCoordinators
              .filter((c) => c.key !== GRAPH_COORDINATOR_KEY)
              .map((c) => (
                <option key={c.key} value={c.key}>
                  {c.key} (Python Program)
                </option>
              ))}
          </select>
        </div>
        <button
          type="button"
          data-testid="create-program-btn"
          disabled={creating}
          onClick={() => void handleCreate()}
          className="inline-flex items-center gap-1.5 rounded bg-primary px-3 py-1.5 text-xs font-medium text-primary-foreground hover:opacity-90 disabled:opacity-50"
        >
          <Plus className="h-3.5 w-3.5" />
          Create Program
        </button>
        {error && <span className="text-xs text-rose-400">{error}</span>}
      </div>

      <section className="space-y-2">
        <h3 className="font-mono text-[11px] uppercase tracking-wider text-muted-foreground">
          Saved Programs ({programs.length})
        </h3>
        {programs.length === 0 ? (
          <p className="text-xs text-muted-foreground">No saved Programs yet.</p>
        ) : (
          <div className="divide-y divide-border rounded border border-border bg-surface">
            {programs.map((prog) => (
              <div
                key={prog.program_id}
                className="flex flex-wrap items-center justify-between gap-3 px-3.5 py-2.5"
              >
                <div className="min-w-0">
                  <div className="flex items-center gap-2">
                    <span className="text-xs font-medium text-foreground">{prog.name}</span>
                    <span className="rounded border border-violet-500/30 bg-violet-500/10 px-1.5 py-0.5 font-mono text-[10px] text-violet-300">
                      {prog.coordinator_key === GRAPH_COORDINATOR_KEY ? "GRAPH" : "PYTHON"}
                    </span>
                    <span className="font-mono text-[10px] text-muted-foreground">
                      {prog.latest_revision ? `@r${prog.latest_revision}` : "unpublished"} · v{prog.version}
                    </span>
                  </div>
                  <div className="font-mono text-[11px] text-muted-foreground">
                    {prog.coordinator_key} · {prog.program_id}
                  </div>
                </div>
                <div className="flex items-center gap-1.5">
                  <button
                    type="button"
                    onClick={() => onOpenInStudio(prog.program_id)}
                    className="inline-flex items-center gap-1 rounded border border-border px-2.5 py-1 text-xs text-foreground hover:bg-accent"
                  >
                    Open in Studio
                    <ArrowUpRight className="h-3 w-3" />
                  </button>
                  <button
                    type="button"
                    onClick={() => setRunTarget(prog)}
                    className="inline-flex items-center gap-1 rounded border border-primary/40 bg-primary/15 px-2.5 py-1 text-xs font-medium text-primary hover:bg-primary/25"
                  >
                    <Play className="h-3 w-3" />
                    Run
                  </button>
                  <button
                    type="button"
                    aria-label={`Delete ${prog.name}`}
                    onClick={async () => {
                      await client.deleteProgram(prog.program_id, prog.version);
                      await onRefresh();
                    }}
                    className="rounded p-1.5 text-muted-foreground hover:bg-rose-500/10 hover:text-rose-400"
                  >
                    <Trash2 className="h-3.5 w-3.5" />
                  </button>
                </div>
              </div>
            ))}
          </div>
        )}
      </section>

      <section className="space-y-2">
        <h3 className="font-mono text-[11px] uppercase tracking-wider text-muted-foreground">
          Installed Python Coordinators ({installedCoordinators.length})
        </h3>
        <div className="divide-y divide-border rounded border border-border bg-surface">
          {installedCoordinators.map((coord) => (
            <div key={coord.key} className="flex items-center justify-between gap-3 px-3.5 py-2.5">
              <div className="min-w-0">
                <div className="font-mono text-xs font-medium text-foreground">{coord.key}</div>
                <div className="text-[11px] text-muted-foreground">
                  {coord.title || coord.description || `Implements ${coord.implements}`}
                </div>
              </div>
              <span className="font-mono text-[10px] text-violet-300">{coord.implements}</span>
            </div>
          ))}
        </div>
      </section>

      {runTarget && (
        <RunLaunchDialog
          program={runTarget}
          onLaunched={async (executionId) => {
            const targetId = runTarget.program_id;
            setRunTarget(null);
            await onRefresh();
            onLaunchedExecution(targetId, executionId);
          }}
          onClose={() => setRunTarget(null)}
        />
      )}
    </div>
  );
}
