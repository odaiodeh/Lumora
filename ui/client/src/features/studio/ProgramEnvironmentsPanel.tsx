import { useState } from "react";
import { Box, Plus, Trash2, X } from "lucide-react";
import type {
  ExecutionProfileSummary,
  GraphDraft,
  NamedEnvironmentSpec,
} from "../../contracts";
import { mutateGraphDeleteEnvironment, mutateGraphSetEnvironment } from "../../domain";

interface ProgramEnvironmentsPanelProps {
  graph: GraphDraft;
  profiles: ExecutionProfileSummary[];
  readOnly: boolean;
  onChangeGraph: (next: GraphDraft) => void;
  onClose: () => void;
}

const ENV_NAME_RE = /^[A-Za-z][A-Za-z0-9_-]{0,63}$/;
const INPUT_CLS =
  "w-full rounded border border-border bg-background px-2 py-1 font-mono text-[11px] text-foreground focus:border-primary focus:outline-none";

export function ProgramEnvironmentsPanel({
  graph,
  profiles,
  readOnly,
  onChangeGraph,
  onClose,
}: ProgramEnvironmentsPanelProps) {
  const retainedProfiles = profiles.filter((p) => p.supports_retained_environments);

  const [envName, setEnvName] = useState("");
  const [kind, setKind] = useState<"owned" | "imported">(() =>
    retainedProfiles.length > 0 ? "owned" : "imported",
  );
  const [profile, setProfile] = useState(() => retainedProfiles[0]?.name ?? "");
  const [description, setDescription] = useState("");
  const [error, setError] = useState<string | null>(null);

  const declaredEntries = Object.entries(graph.environments ?? {}).sort(([a], [b]) =>
    a.localeCompare(b),
  );
  const profileByName = new Map(profiles.map((p) => [p.name, p]));

  const handleAdd = (): void => {
    const trimmed = envName.trim();
    if (!ENV_NAME_RE.test(trimmed)) {
      setError("Name must start with a letter and use A-Z, 0-9, '_' or '-'");
      return;
    }
    const chosenProfile = profile || retainedProfiles[0]?.name || "";
    if (kind === "owned" && !chosenProfile) {
      setError("No retained execution profile is available for owned environments");
      return;
    }
    const spec: NamedEnvironmentSpec =
      kind === "owned"
        ? { kind: "owned", profile: chosenProfile, description: description.trim() }
        : { kind: "imported", description: description.trim() };
    onChangeGraph(mutateGraphSetEnvironment(graph, trimmed, spec));
    setEnvName("");
    setDescription("");
    setError(null);
  };

  return (
    <div data-testid="program-environments-panel" className="space-y-4">
      <div className="flex items-start justify-between gap-2 border-b border-border pb-2.5">
        <div>
          <div className="flex items-center gap-1.5 font-mono text-xs font-semibold text-foreground">
            <Box className="h-3.5 w-3.5 text-primary" />
            Program Environments
          </div>
          <p className="mt-0.5 text-[11px] text-muted-foreground">
            Declare owned execution environments or imported parent environments.
          </p>
        </div>
        <button
          type="button"
          aria-label="Close environments panel"
          onClick={onClose}
          className="rounded p-1 text-muted-foreground hover:bg-accent hover:text-foreground"
        >
          <X className="h-3.5 w-3.5" />
        </button>
      </div>

      {declaredEntries.length === 0 ? (
        <p className="rounded border border-dashed border-border p-3 text-center text-[11px] text-muted-foreground">
          No named environments declared. Operations run as one-off attempts.
        </p>
      ) : (
        <ul className="space-y-2">
          {declaredEntries.map(([name, spec]) => {
            const prof = spec.kind === "owned" ? profileByName.get(spec.profile) : undefined;
            return (
              <li
                key={name}
                data-testid={`declared-env-${name}`}
                className="flex items-start justify-between gap-2 rounded border border-border bg-background p-2"
              >
                <div className="min-w-0 space-y-0.5">
                  <div className="flex items-center gap-1.5">
                    <span className="truncate font-mono text-xs font-medium text-foreground">
                      {name}
                    </span>
                    <span
                      className={`rounded border px-1 py-0.5 font-mono text-[9px] uppercase ${
                        spec.kind === "owned"
                          ? "border-sky-500/35 bg-sky-500/10 text-sky-300"
                          : "border-violet-500/35 bg-violet-500/10 text-violet-300"
                      }`}
                    >
                      {spec.kind}
                    </span>
                    {prof && (
                      <span
                        className={`rounded border px-1 py-0.5 font-mono text-[9px] uppercase ${
                          prof.placement === "sandboxed"
                            ? "border-emerald-500/35 bg-emerald-500/10 text-emerald-300"
                            : "border-amber-500/35 bg-amber-500/10 text-amber-300"
                        }`}
                      >
                        {prof.placement}
                      </span>
                    )}
                  </div>
                  {spec.kind === "owned" && (
                    <div className="truncate font-mono text-[10px] text-muted-foreground">
                      profile: {spec.profile}
                      {prof ? ` (${prof.runner_type})` : ""}
                    </div>
                  )}
                  {spec.description && (
                    <div className="truncate text-[10px] text-muted-foreground">
                      {spec.description}
                    </div>
                  )}
                </div>
                {!readOnly && (
                  <button
                    type="button"
                    aria-label={`Remove environment ${name}`}
                    data-testid={`remove-env-${name}`}
                    onClick={() => onChangeGraph(mutateGraphDeleteEnvironment(graph, name))}
                    className="rounded p-1 text-muted-foreground hover:bg-rose-500/10 hover:text-rose-400"
                  >
                    <Trash2 className="h-3.5 w-3.5" />
                  </button>
                )}
              </li>
            );
          })}
        </ul>
      )}

      {!readOnly && (
        <div className="space-y-2.5 border-t border-border pt-3">
          <div className="font-mono text-[10px] uppercase tracking-wider text-muted-foreground">
            Add Named Environment
          </div>
          <input
            type="text"
            aria-label="Environment name"
            data-testid="env-name-input"
            placeholder="e.g. sandbox_ws"
            value={envName}
            onChange={(e) => setEnvName(e.target.value)}
            className={INPUT_CLS}
          />
          <div className="flex gap-1.5">
            {(["owned", "imported"] as const).map((k) => (
              <button
                key={k}
                type="button"
                data-testid={`env-kind-${k}`}
                onClick={() => setKind(k)}
                className={`flex-1 rounded border px-2 py-1 font-mono text-[10px] uppercase ${
                  kind === k
                    ? "border-primary bg-primary/15 text-primary"
                    : "border-border text-muted-foreground hover:text-foreground"
                }`}
              >
                {k}
              </button>
            ))}
          </div>
          {kind === "owned" && (
            <select
              aria-label="Execution profile"
              data-testid="env-profile-select"
              value={profile || retainedProfiles[0]?.name || ""}
              disabled={retainedProfiles.length === 0}
              onChange={(e) => setProfile(e.target.value)}
              className={INPUT_CLS}
            >
              {retainedProfiles.length === 0 && (
                <option value="">No retained execution profiles configured</option>
              )}
              {retainedProfiles.map((p) => (
                <option key={p.name} value={p.name}>
                  {p.name} ({p.runner_type} · {p.placement})
                </option>
              ))}
            </select>
          )}
          <input
            type="text"
            aria-label="Environment description"
            placeholder="Optional description"
            value={description}
            onChange={(e) => setDescription(e.target.value)}
            className={INPUT_CLS}
          />
          {error && <p className="text-[10px] text-rose-400">{error}</p>}
          <button
            type="button"
            data-testid="add-env-btn"
            disabled={kind === "owned" && retainedProfiles.length === 0}
            onClick={handleAdd}
            className="inline-flex w-full items-center justify-center gap-1 rounded border border-primary/40 bg-primary/15 px-2.5 py-1.5 text-xs font-medium text-primary hover:bg-primary/25 disabled:cursor-not-allowed disabled:opacity-50"
          >
            <Plus className="h-3.5 w-3.5" />
            Add Environment
          </button>
        </div>
      )}
    </div>
  );
}
