import {
  AlertTriangle,
  Box,
  CheckCircle2,
  Code2,
  GitBranch,
  LayoutGrid,
  Play,
  Plus,
  Radio,
  RefreshCw,
  Save,
  UploadCloud,
} from "lucide-react";
import type { AdmissionSummary, DriftReport, ProgramDraft } from "../../contracts";
import { summarizeDrift } from "../../domain";

export type StudioMode = "design" | "json" | "live";

interface StudioToolbarProps {
  programs: ProgramDraft[];
  selectedProgram: ProgramDraft | null;
  admissions: AdmissionSummary[];
  selectedExecutionId: string | null;
  mode: StudioMode;
  isGraphProgram: boolean;
  dirty: boolean;
  saving: boolean;
  hasJsonError: boolean;
  environmentCount: number;
  showEnvironments: boolean;
  drift: DriftReport | null;
  onSelectProgram: (programId: string) => void;
  onSelectExecution: (executionId: string) => void;
  onCreateGraphProgram: () => void;
  onModeChange: (mode: StudioMode) => void;
  onToggleAddStep: () => void;
  onToggleEnvironments: () => void;
  onAutoLayout: () => void;
  onSave: () => void;
  onPublish: () => void;
  onRepublish: () => void;
  onOpenRun: () => void;
}

export function StudioToolbar({
  programs,
  selectedProgram,
  admissions,
  selectedExecutionId,
  mode,
  isGraphProgram,
  dirty,
  saving,
  hasJsonError,
  environmentCount,
  showEnvironments,
  drift,
  onSelectProgram,
  onSelectExecution,
  onCreateGraphProgram,
  onModeChange,
  onToggleAddStep,
  onToggleEnvironments,
  onAutoLayout,
  onSave,
  onPublish,
  onRepublish,
  onOpenRun,
}: StudioToolbarProps) {
  const driftSummary = summarizeDrift(drift);

  return (
    <header className="flex h-12 shrink-0 items-center justify-between gap-3 border-b border-border bg-surface/95 px-3">
      <div className="flex items-center gap-2 min-w-0">
        <select
          aria-label="Active Program"
          value={selectedProgram?.program_id ?? ""}
          onChange={(e) => onSelectProgram(e.target.value)}
          className="max-w-[220px] truncate rounded border border-border bg-background px-2 py-1 text-xs font-medium text-foreground focus:border-primary focus:outline-none"
        >
          {programs.length === 0 && <option value="">No Programs yet</option>}
          {programs.map((p) => (
            <option key={p.program_id} value={p.program_id}>
              {p.name} ({p.latest_revision ? `@r${p.latest_revision}` : "draft"})
            </option>
          ))}
        </select>

        <button
          type="button"
          data-testid="new-graph-program-btn"
          onClick={onCreateGraphProgram}
          className="inline-flex items-center gap-1 rounded border border-border px-2 py-1 text-xs text-muted-foreground hover:bg-accent hover:text-foreground"
        >
          <Plus className="h-3.5 w-3.5" />
          New
        </button>

        {selectedProgram?.latest_revision && (
          <div className="flex items-center gap-1.5">
            {driftSummary.severity === "none" ? (
              <span
                data-testid="drift-badge"
                className="inline-flex items-center gap-1 rounded border border-emerald-500/30 bg-emerald-500/10 px-2 py-0.5 font-mono text-[10px] text-emerald-400"
              >
                <CheckCircle2 className="h-3 w-3" />
                @r{selectedProgram.latest_revision} · {driftSummary.label}
              </span>
            ) : (
              <button
                type="button"
                data-testid="republish-drift-btn"
                onClick={onRepublish}
                className={`inline-flex items-center gap-1 rounded border px-2 py-0.5 font-mono text-[10px] ${
                  driftSummary.severity === "breaking"
                    ? "border-rose-500/45 bg-rose-500/15 text-rose-300 hover:bg-rose-500/25"
                    : "border-amber-500/45 bg-amber-500/15 text-amber-300 hover:bg-amber-500/25"
                }`}
              >
                <AlertTriangle className="h-3 w-3" />
                {driftSummary.label} · Republish
              </button>
            )}
          </div>
        )}
      </div>

      <div
        role="tablist"
        aria-label="Studio Mode"
        className="flex items-center rounded border border-border bg-background p-0.5"
      >
        {(
          [
            ["design", "Design", GitBranch],
            ["json", "JSON Draft", Code2],
            ["live", "Live Run", Radio],
          ] as const
        ).map(([key, label, Icon]) => {
          const disabled = key === "json" && !isGraphProgram;
          return (
            <button
              key={key}
              type="button"
              role="tab"
              aria-selected={mode === key}
              disabled={disabled}
              data-testid={`studio-mode-${key}`}
              onClick={() => onModeChange(key)}
              className={`inline-flex items-center gap-1.5 rounded px-2.5 py-1 text-xs font-medium transition-colors disabled:opacity-40 ${
                mode === key
                  ? "bg-primary/20 text-primary"
                  : "text-muted-foreground hover:text-foreground"
              }`}
            >
              <Icon className="h-3.5 w-3.5" />
              {label}
            </button>
          );
        })}
      </div>

      <div className="flex items-center gap-1.5">
        {mode === "design" && isGraphProgram && selectedProgram && (
          <>
            <button
              type="button"
              data-testid="add-step-btn"
              disabled={hasJsonError}
              onClick={onToggleAddStep}
              className="inline-flex items-center gap-1 rounded border border-border px-2 py-1 text-xs text-foreground hover:bg-accent disabled:opacity-40"
            >
              <Plus className="h-3.5 w-3.5" />
              Add Step
            </button>
            <button
              type="button"
              data-testid="environments-panel-btn"
              disabled={hasJsonError}
              onClick={onToggleEnvironments}
              className={`inline-flex items-center gap-1 rounded border px-2 py-1 text-xs disabled:opacity-40 ${
                showEnvironments
                  ? "border-primary/50 bg-primary/15 text-primary"
                  : "border-border text-foreground hover:bg-accent"
              }`}
            >
              <Box className="h-3.5 w-3.5" />
              Envs ({environmentCount})
            </button>
            <button
              type="button"
              title="Auto-Layout (Dagre)"
              disabled={hasJsonError}
              onClick={onAutoLayout}
              className="inline-flex items-center gap-1 rounded border border-border px-2 py-1 text-xs text-muted-foreground hover:bg-accent hover:text-foreground disabled:opacity-40"
            >
              <LayoutGrid className="h-3.5 w-3.5" />
            </button>
          </>
        )}

        {mode === "live" && admissions.length > 0 && (
          <select
            aria-label="Live Execution"
            value={selectedExecutionId ?? ""}
            onChange={(e) => onSelectExecution(e.target.value)}
            className="max-w-[180px] truncate rounded border border-border bg-background px-2 py-1 font-mono text-[11px] text-foreground"
          >
            {admissions.map((a) => (
              <option key={a.admission.execution_id} value={a.admission.execution_id}>
                {a.admission.execution_id} ({a.status})
              </option>
            ))}
          </select>
        )}

        {selectedProgram && mode !== "live" && (
          <>
            <button
              type="button"
              data-testid="save-program-btn"
              disabled={!dirty || saving || hasJsonError}
              onClick={onSave}
              className="inline-flex items-center gap-1 rounded border border-border px-2.5 py-1 text-xs text-foreground hover:bg-accent disabled:opacity-40"
            >
              <Save className="h-3.5 w-3.5" />
              {saving ? "Saving…" : "Save"}
            </button>
            <button
              type="button"
              data-testid="publish-program-btn"
              disabled={saving || hasJsonError}
              onClick={onPublish}
              className="inline-flex items-center gap-1 rounded border border-violet-500/40 bg-violet-500/15 px-2.5 py-1 text-xs font-medium text-violet-300 hover:bg-violet-500/25 disabled:opacity-40"
            >
              <UploadCloud className="h-3.5 w-3.5" />
              Publish
            </button>
          </>
        )}

        {selectedProgram && (
          <button
            type="button"
            data-testid="open-run-btn"
            onClick={onOpenRun}
            className="inline-flex items-center gap-1 rounded bg-primary px-2.5 py-1 text-xs font-medium text-primary-foreground hover:opacity-90"
          >
            {mode === "live" ? <RefreshCw className="h-3.5 w-3.5" /> : <Play className="h-3.5 w-3.5" />}
            Run
          </button>
        )}
      </div>
    </header>
  );
}
