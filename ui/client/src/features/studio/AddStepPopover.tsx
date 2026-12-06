import { useMemo, useState } from "react";
import { Plus, Search, X } from "lucide-react";
import type { CallStep, CallableDescriptor, ProgramDraft } from "../../contracts";
import { buildDefaultConfigFromSchema, type StepVisualKind } from "../../domain";
import { EffectsBadge, MediationBadge, StepKindBadge } from "../shared/badges";

interface AddStepPopoverProps {
  callables: CallableDescriptor[];
  programs: ProgramDraft[];
  existingUids: string[];
  onAdd: (step: CallStep) => void;
  onClose: () => void;
}

type FilterTab = "ALL" | StepVisualKind;

function deriveKind(item: CallableDescriptor): StepVisualKind {
  if (item.kind === "program") return item.key.includes("review") ? "REVIEW" : "PROGRAM";
  if (item.key.includes("review") || item.tags.some((t) => t.toLowerCase().includes("review"))) {
    return "REVIEW";
  }
  return "OP";
}

function makeUniqueUid(base: string, existing: readonly string[]): string {
  const clean = base
    .replace(/@\d+$/, "")
    .replace(/[^a-zA-Z0-9_]+/g, "_")
    .replace(/^_+|_+$/g, "")
    .toLowerCase() || "step";
  const taken = new Set(existing);
  let idx = 1;
  while (taken.has(`${clean}_${idx}`)) idx += 1;
  return `${clean}_${idx}`;
}

export function AddStepPopover({
  callables,
  programs,
  existingUids,
  onAdd,
  onClose,
}: AddStepPopoverProps) {
  const [tab, setTab] = useState<FilterTab>("ALL");
  const [query, setQuery] = useState("");
  const [contractFilter, setContractFilter] = useState("");

  const publishedPrograms = useMemo(
    () => programs.filter((p) => p.latest_revision !== null && p.latest_revision !== undefined),
    [programs],
  );

  const filteredCallables = useMemo(() => {
    const q = query.trim().toLowerCase();
    const cf = contractFilter.trim().toLowerCase();
    return callables.filter((item) => {
      if (tab !== "ALL" && deriveKind(item) !== tab) return false;
      if (cf) {
        const contracts = item.kind === "operation" ? item.implements : [item.implements];
        if (!contracts.some((c) => c.toLowerCase().includes(cf))) return false;
      }
      if (!q) return true;
      return (
        item.key.toLowerCase().includes(q) ||
        item.title.toLowerCase().includes(q) ||
        item.description.toLowerCase().includes(q)
      );
    });
  }, [callables, tab, query, contractFilter]);

  const handlePickCallable = (item: CallableDescriptor): void => {
    const uid = makeUniqueUid(item.key.split(".").pop() ?? item.key, existingUids);
    if (item.kind === "operation") {
      onAdd({
        uid,
        binding: {
          kind: "operation",
          operation_key: item.key,
          config: buildDefaultConfigFromSchema(item.config_schema),
        },
        input_mapping: {},
        channel_writes: [],
      });
    } else {
      onAdd({
        uid,
        binding: {
          kind: "program",
          inline_coordinator_key: item.key,
          inline_config: buildDefaultConfigFromSchema(item.config_schema),
          environment_imports: {},
        },
        input_mapping: {},
        channel_writes: [],
      });
    }
    onClose();
  };

  const handlePickPinnedProgram = (prog: ProgramDraft): void => {
    const uid = makeUniqueUid(prog.name, existingUids);
    onAdd({
      uid,
      binding: {
        kind: "program",
        program_id: prog.program_id,
        revision: prog.latest_revision ?? 1,
        environment_imports: {},
      },
      input_mapping: {},
      channel_writes: [],
    });
    onClose();
  };

  return (
    <div
      role="dialog"
      aria-label="Add CallStep Picker"
      className="w-[380px] rounded-md border border-border bg-popover/95 shadow-2xl backdrop-blur"
    >
      <div className="flex items-center justify-between border-b border-border px-3 py-2">
        <div className="flex items-center gap-1.5 text-xs font-medium text-foreground">
          <Plus className="h-3.5 w-3.5 text-primary" />
          Add CallStep
        </div>
        <button
          type="button"
          aria-label="Close Add Step picker"
          onClick={onClose}
          className="rounded p-0.5 text-muted-foreground hover:bg-accent hover:text-foreground"
        >
          <X className="h-3.5 w-3.5" />
        </button>
      </div>

      <div className="space-y-2 border-b border-border p-2.5">
        <div className="relative">
          <Search className="pointer-events-none absolute left-2 top-2 h-3.5 w-3.5 text-muted-foreground" />
          <input
            type="text"
            aria-label="Search callables"
            placeholder="Search operations, programs, reviews…"
            value={query}
            onChange={(e) => setQuery(e.target.value)}
            className="w-full rounded border border-border bg-background py-1.5 pl-7 pr-2.5 text-xs text-foreground placeholder:text-muted-foreground focus:border-primary focus:outline-none"
          />
        </div>
        <div className="flex items-center justify-between gap-2">
          <div className="flex items-center gap-1">
            {(["ALL", "OP", "PROGRAM", "REVIEW"] as const).map((f) => (
              <button
                key={f}
                type="button"
                onClick={() => setTab(f)}
                className={`rounded px-2 py-0.5 font-mono text-[10px] ${
                  tab === f
                    ? "bg-primary/20 text-primary border border-primary/40"
                    : "text-muted-foreground hover:bg-accent"
                }`}
              >
                {f}
              </button>
            ))}
          </div>
          <input
            type="text"
            aria-label="Filter by contract"
            placeholder="contract…"
            value={contractFilter}
            onChange={(e) => setContractFilter(e.target.value)}
            className="w-28 rounded border border-border bg-background px-2 py-0.5 font-mono text-[10px] text-foreground placeholder:text-muted-foreground focus:border-primary focus:outline-none"
          />
        </div>
      </div>

      <div className="max-h-72 overflow-y-auto divide-y divide-border/60">
        {(tab === "ALL" || tab === "PROGRAM") && publishedPrograms.length > 0 && (
          <div className="p-2">
            <div className="mb-1 px-1 font-mono text-[10px] uppercase tracking-wider text-muted-foreground">
              Pinned Programs (ProgramSlot)
            </div>
            {publishedPrograms.map((prog) => (
              <button
                key={prog.program_id}
                type="button"
                onClick={() => handlePickPinnedProgram(prog)}
                className="flex w-full items-center justify-between rounded px-2 py-1.5 text-left hover:bg-accent"
              >
                <div className="min-w-0">
                  <div className="truncate text-xs font-medium text-foreground">{prog.name}</div>
                  <div className="truncate font-mono text-[10px] text-muted-foreground">
                    {prog.coordinator_key} · @r{prog.latest_revision}
                  </div>
                </div>
                <StepKindBadge kind="PROGRAM" />
              </button>
            ))}
          </div>
        )}

        <div className="p-2">
          <div className="mb-1 px-1 font-mono text-[10px] uppercase tracking-wider text-muted-foreground">
            Catalog Callables ({filteredCallables.length})
          </div>
          {filteredCallables.length === 0 ? (
            <p className="px-2 py-3 text-xs text-muted-foreground">No matching callables.</p>
          ) : (
            filteredCallables.map((item) => {
              const kind = deriveKind(item);
              return (
                <button
                  key={item.key}
                  type="button"
                  data-testid={`pick-callable-${item.key}`}
                  onClick={() => handlePickCallable(item)}
                  className="flex w-full flex-col gap-1 rounded px-2 py-2 text-left hover:bg-accent"
                >
                  <div className="flex items-center justify-between gap-2">
                    <span className="truncate text-xs font-medium text-foreground">
                      {item.title || item.key}
                    </span>
                    <StepKindBadge kind={kind} />
                  </div>
                  <div className="flex flex-wrap items-center gap-1">
                    <span className="font-mono text-[10px] text-muted-foreground">{item.key}</span>
                    {item.kind === "operation" && (
                      <>
                        <EffectsBadge effects={item.effects} />
                        <MediationBadge mediation={item.mediation} />
                      </>
                    )}
                  </div>
                </button>
              );
            })
          )}
        </div>
      </div>
    </div>
  );
}
