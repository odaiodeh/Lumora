import { Handle, Position, type NodeProps } from "@xyflow/react";
import { ArrowUpRight, ShieldAlert } from "lucide-react";
import type { StudioNodeData } from "../../domain";
import { EffectsBadge, MediationBadge, RunStatusBadge, StepKindBadge } from "../shared/badges";

export interface CallStepNodeCallbacks {
  onDrillDownChild?: (childExecutionId: string, label: string) => void;
}

export function CallStepNode({
  data,
  selected,
}: NodeProps & { data: StudioNodeData & CallStepNodeCallbacks }) {
  const statusRing =
    data.liveStatus === "running"
      ? "border-sky-400 shadow-[0_0_0_1px_rgba(56,189,248,0.4)]"
      : data.liveStatus === "completed"
        ? "border-emerald-500/70"
        : data.liveStatus === "failed"
          ? "border-rose-500/80"
          : selected
            ? "border-primary shadow-[0_0_0_1px_hsl(var(--primary))]"
            : "border-border hover:border-muted-foreground/50";

  return (
    <div
      data-testid={`callstep-node-${data.uid}`}
      className={`min-w-[236px] max-w-[272px] rounded-md border bg-surface/95 px-3 py-2.5 text-left transition-colors ${statusRing}`}
    >
      <Handle
        type="target"
        position={Position.Left}
        className="!h-2.5 !w-2.5 !border !border-border !bg-muted-foreground"
      />

      <div className="flex items-center justify-between gap-1.5">
        <div className="flex items-center gap-1.5 min-w-0">
          <StepKindBadge kind={data.kind} />
          {data.isEntry && (
            <span className="rounded border border-emerald-500/30 bg-emerald-500/10 px-1 py-0.5 font-mono text-[9px] uppercase text-emerald-400">
              entry
            </span>
          )}
        </div>
        <div className="flex items-center gap-1">
          {data.hasPendingApproval && (
            <span
              className="inline-flex items-center gap-0.5 rounded border border-amber-500/40 bg-amber-500/15 px-1 py-0.5 font-mono text-[9px] text-amber-300"
              title="Pending mediated tool approval"
            >
              <ShieldAlert className="h-2.5 w-2.5" />
              APPROVAL
            </span>
          )}
          {data.visitCount > 0 && (
            <span
              data-testid={`occurrence-badge-${data.uid}`}
              className="rounded border border-sky-500/40 bg-sky-500/15 px-1.5 py-0.5 font-mono text-[10px] font-medium text-sky-300"
              title={`Latest occurrence ${data.latestOccurrenceKey ?? `${data.uid}#${data.visitCount}`}`}
            >
              {data.latestOccurrenceKey ?? `${data.uid}#${data.visitCount}`}
            </span>
          )}
        </div>
      </div>

      <div className="mt-1.5 truncate font-mono text-xs font-medium text-foreground">
        {data.uid}
      </div>
      <div className="truncate text-[11px] text-muted-foreground" title={data.targetKey}>
        {data.targetLabel}
      </div>

      <div className="mt-2 flex flex-wrap items-center justify-between gap-1">
        <div className="flex flex-wrap items-center gap-1">
          {data.effects && <EffectsBadge effects={data.effects} />}
          {data.mediation && <MediationBadge mediation={data.mediation} />}
          {data.environment && (
            <span
              data-testid={`step-env-badge-${data.uid}`}
              className="rounded border border-sky-500/35 bg-sky-500/10 px-1 py-0.5 font-mono text-[9px] text-sky-300"
            >
              env:{data.environment}
            </span>
          )}
          {data.pinnedRevision !== null && data.pinnedRevision !== undefined && (
            <span className="rounded border border-violet-500/30 bg-violet-500/10 px-1 py-0.5 font-mono text-[9px] text-violet-300">
              @r{data.pinnedRevision}
            </span>
          )}
          {data.isInline && (
            <span className="rounded border border-violet-500/30 bg-violet-500/10 px-1 py-0.5 font-mono text-[9px] text-violet-300">
              inline
            </span>
          )}
        </div>

        {data.liveStatus && <RunStatusBadge status={data.liveStatus} />}
      </div>

      {data.childExecutionId && data.onDrillDownChild && (
        <button
          type="button"
          onClick={(e) => {
            e.stopPropagation();
            data.onDrillDownChild?.(data.childExecutionId!, data.uid);
          }}
          className="mt-2 flex w-full items-center justify-center gap-1 rounded border border-violet-500/30 bg-violet-500/10 px-2 py-1 font-mono text-[10px] text-violet-300 hover:bg-violet-500/20"
        >
          Inspect child
          <ArrowUpRight className="h-3 w-3" />
        </button>
      )}

      <Handle
        type="source"
        position={Position.Right}
        className="!h-2.5 !w-2.5 !border !border-border !bg-muted-foreground"
      />
    </div>
  );
}
