import { useState } from "react";
import { AlertTriangle, Box, Plus, Trash2 } from "lucide-react";
import type {
  CallStep,
  ExecutionProfileSummary,
  GraphDraft,
  Mediation,
} from "../../contracts";
import { mutateGraphUpdateStep } from "../../domain";

interface StepEnvironmentSectionProps {
  graph: GraphDraft;
  step: CallStep;
  profiles: ExecutionProfileSummary[];
  opMediation?: Mediation;
  readOnly: boolean;
  onChangeGraph: (next: GraphDraft) => void;
}

const INPUT_CLS =
  "w-full rounded border border-border bg-background px-2 py-1 font-mono text-[11px] text-foreground focus:border-primary focus:outline-none";

export function StepEnvironmentSection({
  graph,
  step,
  profiles,
  opMediation,
  readOnly,
  onChangeGraph,
}: StepEnvironmentSectionProps) {
  const [newChildEnv, setNewChildEnv] = useState("");
  const [newParentEnv, setNewParentEnv] = useState("");

  const declaredEntries = Object.entries(graph.environments ?? {}).sort(([a], [b]) =>
    a.localeCompare(b),
  );
  const profileByName = new Map(profiles.map((p) => [p.name, p]));

  if (step.binding.kind === "operation") {
    const selectedEnv = step.binding.environment ?? "";
    const selectedSpec = selectedEnv ? graph.environments?.[selectedEnv] : undefined;
    const selectedProf =
      selectedSpec?.kind === "owned" ? profileByName.get(selectedSpec.profile) : undefined;
    const unsafeTrustedWarning =
      opMediation === "none" && selectedProf?.placement === "trusted";

    return (
      <div className="space-y-1.5 border-b border-border pb-3">
        <label
          htmlFor={`step-env-${step.uid}`}
          className="flex items-center gap-1.5 font-mono text-[10px] uppercase tracking-wider text-muted-foreground"
        >
          <Box className="h-3 w-3 text-primary" />
          Target Environment
        </label>
        <select
          id={`step-env-${step.uid}`}
          data-testid={`step-env-select-${step.uid}`}
          aria-label="Target environment"
          disabled={readOnly}
          value={selectedEnv}
          onChange={(e) => {
            if (step.binding.kind !== "operation") return;
            const nextEnv = e.target.value || null;
            onChangeGraph(
              mutateGraphUpdateStep(graph, {
                ...step,
                binding: { ...step.binding, environment: nextEnv },
              }),
            );
          }}
          className={INPUT_CLS}
        >
          <option value="">(default / one-off attempt)</option>
          {declaredEntries.map(([name, spec]) => (
            <option key={name} value={name}>
              {name} ({spec.kind === "owned" ? `owned · ${spec.profile}` : "imported"})
            </option>
          ))}
        </select>
        {unsafeTrustedWarning && (
          <div
            role="alert"
            className="flex items-start gap-1.5 rounded border border-rose-500/40 bg-rose-500/10 p-1.5 text-[10px] text-rose-300"
          >
            <AlertTriangle className="mt-0.5 h-3 w-3 shrink-0" />
            <span>
              Mediation.NONE requires a SANDBOXED profile; Publish will reject trusted profile{" "}
              &apos;{selectedProf?.name}&apos;.
            </span>
          </div>
        )}
      </div>
    );
  }

  const imports = step.binding.environment_imports ?? {};
  const importEntries = Object.entries(imports).sort(([a], [b]) => a.localeCompare(b));
  const parentEnvNames = declaredEntries.map(([name]) => name);

  const handleAddImport = (): void => {
    if (step.binding.kind !== "program") return;
    const childKey = newChildEnv.trim();
    const parentKey = newParentEnv || parentEnvNames[0] || "";
    if (!childKey || !parentKey) return;
    onChangeGraph(
      mutateGraphUpdateStep(graph, {
        ...step,
        binding: {
          ...step.binding,
          environment_imports: { ...imports, [childKey]: parentKey },
        },
      }),
    );
    setNewChildEnv("");
  };

  const handleRemoveImport = (childKey: string): void => {
    if (step.binding.kind !== "program") return;
    const next = { ...imports };
    delete next[childKey];
    onChangeGraph(
      mutateGraphUpdateStep(graph, {
        ...step,
        binding: { ...step.binding, environment_imports: next },
      }),
    );
  };

  return (
    <div data-testid="child-env-imports-section" className="space-y-2 border-b border-border pb-3">
      <div className="flex items-center gap-1.5 font-mono text-[10px] uppercase tracking-wider text-muted-foreground">
        <Box className="h-3 w-3 text-violet-300" />
        Child `environment_imports`
      </div>
      {importEntries.length === 0 ? (
        <p className="text-[10px] text-muted-foreground">
          No parent environments borrowed by this child Program.
        </p>
      ) : (
        <ul className="space-y-1">
          {importEntries.map(([childKey, parentKey]) => (
            <li
              key={childKey}
              data-testid={`env-import-row-${childKey}`}
              className="flex items-center justify-between gap-2 rounded border border-border bg-background px-2 py-1 font-mono text-[10px]"
            >
              <span className="truncate">
                <span className="text-violet-300">{childKey}</span>
                <span className="text-muted-foreground"> &lt;- </span>
                <span className="text-sky-300">{parentKey}</span>
              </span>
              {!readOnly && (
                <button
                  type="button"
                  aria-label={`Remove import ${childKey}`}
                  onClick={() => handleRemoveImport(childKey)}
                  className="text-muted-foreground hover:text-rose-400"
                >
                  <Trash2 className="h-3 w-3" />
                </button>
              )}
            </li>
          ))}
        </ul>
      )}
      {!readOnly && (
        <div className="space-y-1.5">
          <div className="flex gap-1.5">
            <input
              type="text"
              aria-label="Child environment name"
              data-testid="child-env-name-input"
              placeholder="child env name"
              value={newChildEnv}
              onChange={(e) => setNewChildEnv(e.target.value)}
              className={INPUT_CLS}
            />
            <select
              aria-label="Parent environment source"
              data-testid="parent-env-source-select"
              value={newParentEnv || parentEnvNames[0] || ""}
              onChange={(e) => setNewParentEnv(e.target.value)}
              className={INPUT_CLS}
            >
              {parentEnvNames.length === 0 && <option value="">(declare env first)</option>}
              {parentEnvNames.map((name) => (
                <option key={name} value={name}>
                  {name}
                </option>
              ))}
            </select>
          </div>
          <button
            type="button"
            data-testid="add-env-import-btn"
            disabled={!newChildEnv.trim() || parentEnvNames.length === 0}
            onClick={handleAddImport}
            className="inline-flex items-center gap-1 rounded border border-border px-2 py-1 font-mono text-[10px] text-foreground hover:bg-accent disabled:opacity-40"
          >
            <Plus className="h-3 w-3" />
            Map Environment Import
          </button>
        </div>
      )}
    </div>
  );
}
