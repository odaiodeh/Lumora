import { useEffect, useMemo, useState } from "react";
import { Search } from "lucide-react";
import type { EffectiveShape, OperationDescriptor } from "../../contracts";
import { EffectsBadge, MediationBadge, TrustTierBadge } from "../shared/badges";
import { useControlPlane } from "../shared/ControlPlaneContext";

interface OperationsTabProps {
  operations: OperationDescriptor[];
}

export function OperationsTab({ operations }: OperationsTabProps) {
  const { client } = useControlPlane();
  const [query, setQuery] = useState("");
  const [effectsFilter, setEffectsFilter] = useState<string>("all");
  const [selectedKey, setSelectedKey] = useState<string | null>(operations[0]?.key ?? null);
  const [shape, setShape] = useState<EffectiveShape | null>(null);

  const filtered = useMemo(() => {
    const q = query.trim().toLowerCase();
    return operations.filter((op) => {
      if (effectsFilter !== "all" && op.effects !== effectsFilter) return false;
      if (!q) return true;
      return (
        op.key.toLowerCase().includes(q) ||
        op.title.toLowerCase().includes(q) ||
        op.implements.some((c) => c.toLowerCase().includes(q))
      );
    });
  }, [operations, query, effectsFilter]);

  const selected = filtered.find((op) => op.key === selectedKey) ?? filtered[0] ?? null;

  useEffect(() => {
    if (!selected) {
      setShape(null);
      return;
    }
    let active = true;
    void client
      .evaluateOperationShape(selected.key, {})
      .then((res) => {
        if (active) setShape(res);
      })
      .catch(() => {
        if (active) setShape(null);
      });
    return () => {
      active = false;
    };
  }, [client, selected?.key]);

  return (
    <div className="grid h-full grid-cols-1 gap-4 lg:grid-cols-[1fr_360px]">
      <div className="space-y-3">
        <div className="flex flex-wrap items-center gap-2">
          <div className="relative flex-1 min-w-[200px]">
            <Search className="pointer-events-none absolute left-2.5 top-2 h-3.5 w-3.5 text-muted-foreground" />
            <input
              type="text"
              aria-label="Filter operations"
              placeholder="Filter by key, title, or @contract…"
              value={query}
              onChange={(e) => setQuery(e.target.value)}
              className="w-full rounded border border-border bg-background py-1.5 pl-8 pr-2.5 text-xs text-foreground focus:border-primary focus:outline-none"
            />
          </div>
          <select
            aria-label="Filter by Effects"
            value={effectsFilter}
            onChange={(e) => setEffectsFilter(e.target.value)}
            className="rounded border border-border bg-background px-2.5 py-1.5 font-mono text-xs text-foreground"
          >
            <option value="all">Effects: ALL</option>
            <option value="pure">PURE</option>
            <option value="idempotent">IDEMPOTENT</option>
            <option value="reconcilable">RECONCILABLE</option>
            <option value="unsafe">UNSAFE</option>
          </select>
        </div>

        <div className="divide-y divide-border rounded border border-border bg-surface">
          {filtered.length === 0 ? (
            <p className="p-4 text-xs text-muted-foreground">No matching Operations.</p>
          ) : (
            filtered.map((op) => (
              <button
                key={op.key}
                type="button"
                onClick={() => setSelectedKey(op.key)}
                className={`flex w-full items-start justify-between gap-3 px-3.5 py-2.5 text-left transition-colors ${
                  selected?.key === op.key ? "bg-primary/10" : "hover:bg-accent/60"
                }`}
              >
                <div className="min-w-0 space-y-1">
                  <div className="font-mono text-xs font-medium text-foreground">{op.key}</div>
                  <div className="text-[11px] text-muted-foreground">
                    {op.title || op.description || op.implements.join(", ")}
                  </div>
                  <div className="flex flex-wrap gap-1">
                    {op.implements.map((c) => (
                      <span
                        key={c}
                        className="rounded border border-border px-1.5 py-0.5 font-mono text-[10px] text-violet-300"
                      >
                        {c}
                      </span>
                    ))}
                  </div>
                </div>
                <div className="flex shrink-0 flex-wrap justify-end gap-1">
                  <EffectsBadge effects={op.effects} />
                  <MediationBadge mediation={op.mediation} />
                  <TrustTierBadge tier={op.trust_tier} />
                </div>
              </button>
            ))
          )}
        </div>
      </div>

      <aside className="space-y-3 rounded border border-border bg-surface p-3.5">
        {selected ? (
          <>
            <div className="border-b border-border pb-2.5">
              <div className="font-mono text-xs font-semibold text-foreground">{selected.key}</div>
              <p className="mt-1 text-xs text-muted-foreground">
                {selected.description || selected.title}
              </p>
              <div className="mt-2 flex flex-wrap gap-1">
                <EffectsBadge effects={selected.effects} />
                <MediationBadge mediation={selected.mediation} />
                <TrustTierBadge tier={selected.trust_tier} />
              </div>
            </div>

            {selected.host_ports.length > 0 && (
              <div className="space-y-1">
                <div className="font-mono text-[10px] uppercase text-muted-foreground">
                  Required @host_port
                </div>
                <div className="flex flex-wrap gap-1">
                  {selected.host_ports.map((hp) => (
                    <span
                      key={hp}
                      className="rounded border border-amber-500/35 bg-amber-500/10 px-1.5 py-0.5 font-mono text-[10px] text-amber-300"
                    >
                      {hp}
                    </span>
                  ))}
                </div>
              </div>
            )}

            <div className="space-y-1">
              <div className="font-mono text-[10px] uppercase text-muted-foreground">
                Input Schema ({shape?.contract_key ?? selected.implements[0]})
              </div>
              <pre className="max-h-40 overflow-auto rounded border border-border bg-background p-2 font-mono text-[10px] text-muted-foreground">
                {JSON.stringify(shape?.input_schema ?? {}, null, 2)}
              </pre>
            </div>

            <div className="space-y-1">
              <div className="font-mono text-[10px] uppercase text-muted-foreground">
                Output Schema
              </div>
              <pre className="max-h-40 overflow-auto rounded border border-border bg-background p-2 font-mono text-[10px] text-muted-foreground">
                {JSON.stringify(shape?.output_schema ?? {}, null, 2)}
              </pre>
            </div>
          </>
        ) : (
          <p className="text-xs text-muted-foreground">Select an Operation to inspect schemas.</p>
        )}
      </aside>
    </div>
  );
}
