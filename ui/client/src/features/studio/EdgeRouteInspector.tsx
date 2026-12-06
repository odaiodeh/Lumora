import { Plus, Repeat, Trash2 } from "lucide-react";
import type { ConditionOp, GraphDraft, GraphRoute, JsonValue } from "../../contracts";
import {
  mutateGraphConvertRouteMode,
  mutateGraphDeleteEdge,
  mutateGraphUpsertRoute,
  type StudioEdgeData,
} from "../../domain";

interface EdgeRouteInspectorProps {
  graph: GraphDraft;
  edge: StudioEdgeData;
  readOnly?: boolean;
  onChangeGraph: (next: GraphDraft) => void;
  onClose: () => void;
}

const CONDITION_OPS: ConditionOp[] = [
  "equals",
  "not_equals",
  "in",
  "exists",
  "truthy",
  "falsy",
];

const INPUT_CLS =
  "w-full rounded border border-border bg-background px-2 py-1 font-mono text-[11px] text-foreground focus:border-primary focus:outline-none";

function parseLiteral(raw: string): JsonValue {
  const trimmed = raw.trim();
  if (!trimmed) return "";
  try {
    return JSON.parse(trimmed) as JsonValue;
  } catch {
    return raw;
  }
}

export function EdgeRouteInspector({
  graph,
  edge,
  readOnly = false,
  onChangeGraph,
  onClose,
}: EdgeRouteInspectorProps) {
  const stepUids = graph.steps.map((s) => s.uid);
  const currentRoute = graph.routes[edge.sourceUid] ?? null;
  const activeMode: "edge" | "match" | "rule" =
    currentRoute?.kind === "match"
      ? "match"
      : currentRoute?.kind === "rule"
        ? "rule"
        : "edge";

  const switchMode = (nextMode: "edge" | "match" | "rule"): void => {
    if (readOnly) return;
    onChangeGraph(
      mutateGraphConvertRouteMode(
        graph,
        edge.sourceUid,
        edge.targetUid,
        nextMode === "edge" ? "direct" : nextMode,
      ),
    );
  };

  const setRoute = (route: GraphRoute): void => {
    if (readOnly) return;
    onChangeGraph(mutateGraphUpsertRoute(graph, edge.sourceUid, route));
  };

  return (
    <div className="space-y-4">
      <div className="flex items-center justify-between">
        <div>
          <div className="font-mono text-xs font-medium text-foreground">
            {edge.sourceUid} → {edge.targetUid}
          </div>
          <p className="text-[11px] text-muted-foreground">
            Coordinator-local routing (zero worker calls)
          </p>
        </div>
        {edge.isLoopBackEdge && (
          <span className="inline-flex items-center gap-1 rounded border border-amber-500/40 bg-amber-500/15 px-1.5 py-0.5 font-mono text-[10px] text-amber-300">
            <Repeat className="h-3 w-3" />
            Loop
          </span>
        )}
      </div>

      <div className="grid grid-cols-3 gap-1 rounded border border-border bg-background p-0.5">
        {(
          [
            ["edge", "Direct"],
            ["match", "MatchRoute"],
            ["rule", "RuleRoute"],
          ] as const
        ).map(([mode, label]) => (
          <button
            key={mode}
            type="button"
            disabled={readOnly}
            data-testid={`route-mode-${mode}`}
            onClick={() => switchMode(mode)}
            className={`rounded px-2 py-1 font-mono text-[10px] disabled:opacity-50 ${
              activeMode === mode
                ? "bg-primary/20 text-primary"
                : "text-muted-foreground hover:text-foreground"
            }`}
          >
            {label}
          </button>
        ))}
      </div>

      {activeMode === "edge" && (
        <div className="space-y-3 rounded border border-border p-3">
          <p className="text-xs text-muted-foreground">
            Unconditional control edge from{" "}
            <code className="font-mono text-foreground">{edge.sourceUid}</code> to{" "}
            <code className="font-mono text-foreground">{edge.targetUid}</code>. Promote to{" "}
            <strong className="text-foreground">MatchRoute</strong> or{" "}
            <strong className="text-foreground">RuleRoute</strong> for branching or bounded loops.
          </p>
          {!readOnly && (
            <button
              type="button"
              onClick={() => {
                onChangeGraph(mutateGraphDeleteEdge(graph, edge.sourceUid, edge.targetUid));
                onClose();
              }}
              className="inline-flex items-center gap-1 rounded border border-rose-500/35 bg-rose-500/10 px-2.5 py-1 text-xs text-rose-400 hover:bg-rose-500/20"
            >
              <Trash2 className="h-3 w-3" />
              Delete Edge
            </button>
          )}
        </div>
      )}

      {currentRoute?.kind === "match" && (
        <div className="space-y-3">
          <div className="space-y-1">
            <label className="text-[11px] font-medium text-foreground" htmlFor="match-source-expr">
              Match source expression
            </label>
            <input
              id="match-source-expr"
              type="text"
              className={INPUT_CLS}
              value={currentRoute.source_expr}
              onChange={(e) => setRoute({ ...currentRoute, source_expr: e.target.value })}
            />
          </div>

          <div className="space-y-2">
            <div className="flex items-center justify-between">
              <span className="font-mono text-[10px] uppercase text-muted-foreground">
                Match Cases ({currentRoute.cases.length})
              </span>
              <button
                type="button"
                onClick={() =>
                  setRoute({
                    ...currentRoute,
                    cases: [
                      ...currentRoute.cases,
                      { equals: "next", targets: [edge.targetUid], end: false },
                    ],
                  })
                }
                className="inline-flex items-center gap-1 rounded border border-border px-2 py-0.5 font-mono text-[10px] text-foreground hover:bg-accent"
              >
                <Plus className="h-3 w-3" />
                Case
              </button>
            </div>
            {currentRoute.cases.map((c, idx) => (
              <div key={idx} className="space-y-1.5 rounded border border-border p-2">
                <div className="flex items-center gap-1.5">
                  <input
                    aria-label={`Case ${idx + 1} equals`}
                    type="text"
                    className={INPUT_CLS}
                    value={typeof c.equals === "string" ? c.equals : JSON.stringify(c.equals)}
                    onChange={(e) => {
                      const nextCases = currentRoute.cases.map((item, i) =>
                        i === idx ? { ...item, equals: parseLiteral(e.target.value) } : item,
                      );
                      setRoute({ ...currentRoute, cases: nextCases });
                    }}
                  />
                  <select
                    aria-label={`Case ${idx + 1} target`}
                    className={INPUT_CLS}
                    value={c.targets[0] ?? ""}
                    onChange={(e) => {
                      const nextCases = currentRoute.cases.map((item, i) =>
                        i === idx
                          ? { ...item, targets: e.target.value ? [e.target.value] : [] }
                          : item,
                      );
                      setRoute({ ...currentRoute, cases: nextCases });
                    }}
                  >
                    <option value="">End graph</option>
                    {stepUids.map((uid) => (
                      <option key={uid} value={uid}>
                        → {uid}
                      </option>
                    ))}
                  </select>
                </div>
              </div>
            ))}
          </div>
        </div>
      )}

      {currentRoute?.kind === "rule" && (
        <div className="space-y-3">
          <div className="flex items-center justify-between">
            <span className="font-mono text-[10px] uppercase text-muted-foreground">
              Rule Clauses ({currentRoute.rules.length})
            </span>
            <button
              type="button"
              onClick={() =>
                setRoute({
                  ...currentRoute,
                  rules: [
                    ...currentRoute.rules,
                    {
                      path: `results.${edge.sourceUid}.ok`,
                      op: "equals",
                      value: false,
                      targets: [edge.targetUid],
                      end: false,
                    },
                  ],
                })
              }
              className="inline-flex items-center gap-1 rounded border border-border px-2 py-0.5 font-mono text-[10px] text-foreground hover:bg-accent"
            >
              <Plus className="h-3 w-3" />
              Rule
            </button>
          </div>
          {currentRoute.rules.map((r, idx) => (
            <div key={idx} className="space-y-1.5 rounded border border-border p-2">
              <input
                aria-label={`Rule ${idx + 1} path`}
                type="text"
                className={INPUT_CLS}
                value={r.path}
                onChange={(e) => {
                  const next = currentRoute.rules.map((item, i) =>
                    i === idx ? { ...item, path: e.target.value } : item,
                  );
                  setRoute({ ...currentRoute, rules: next });
                }}
              />
              <div className="grid grid-cols-2 gap-1.5">
                <select
                  aria-label={`Rule ${idx + 1} operator`}
                  className={INPUT_CLS}
                  value={r.op}
                  onChange={(e) => {
                    const next = currentRoute.rules.map((item, i) =>
                      i === idx ? { ...item, op: e.target.value as ConditionOp } : item,
                    );
                    setRoute({ ...currentRoute, rules: next });
                  }}
                >
                  {CONDITION_OPS.map((op) => (
                    <option key={op} value={op}>
                      {op}
                    </option>
                  ))}
                </select>
                <input
                  aria-label={`Rule ${idx + 1} value`}
                  type="text"
                  placeholder="value"
                  className={INPUT_CLS}
                  value={r.value === undefined || r.value === null ? "" : String(r.value)}
                  onChange={(e) => {
                    const next = currentRoute.rules.map((item, i) =>
                      i === idx ? { ...item, value: parseLiteral(e.target.value) } : item,
                    );
                    setRoute({ ...currentRoute, rules: next });
                  }}
                />
              </div>
              <select
                aria-label={`Rule ${idx + 1} target`}
                className={INPUT_CLS}
                value={r.targets[0] ?? ""}
                onChange={(e) => {
                  const next = currentRoute.rules.map((item, i) =>
                    i === idx
                      ? { ...item, targets: e.target.value ? [e.target.value] : [] }
                      : item,
                  );
                  setRoute({ ...currentRoute, rules: next });
                }}
              >
                <option value="">End graph</option>
                {stepUids.map((uid) => (
                  <option key={uid} value={uid}>
                    → {uid}
                  </option>
                ))}
              </select>
            </div>
          ))}
        </div>
      )}

      <div className="space-y-1.5 border-t border-border pt-3">
        <label htmlFor="loop-max-steps" className="text-[11px] font-medium text-foreground">
          Bounded-Loop Visit Guard (`max_steps` / WorkBudget)
        </label>
        <input
          id="loop-max-steps"
          type="number"
          min={1}
          max={2000}
          className={INPUT_CLS}
          value={graph.max_steps}
          onChange={(e) => {
            const parsed = Number.parseInt(e.target.value, 10);
            if (Number.isFinite(parsed) && parsed >= 1 && parsed <= 2000) {
              onChangeGraph({ ...graph, max_steps: parsed });
            }
          }}
        />
        <p className="text-[10px] text-muted-foreground">
          Caps total reducible loop visits alongside admitted WorkLimits.
        </p>
      </div>
    </div>
  );
}
