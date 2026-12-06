import { BaseEdge, EdgeLabelRenderer, getBezierPath, type EdgeProps } from "@xyflow/react";
import type { StudioEdgeData } from "../../domain";

export interface RouteEdgeCallbacks {
  onSelectEdge?: (edge: StudioEdgeData) => void;
}

export function RouteEdge({
  id,
  source,
  target,
  sourceX,
  sourceY,
  targetX,
  targetY,
  sourcePosition,
  targetPosition,
  selected,
  data,
}: EdgeProps & { data?: StudioEdgeData & RouteEdgeCallbacks }) {
  const edgeKind = data?.edgeKind ?? "edge";
  const isLoop = Boolean(data?.isLoopBackEdge);
  const isSelfLoop = source === target;

  let edgePath: string;
  let labelX: number;
  let labelY: number;

  if (isSelfLoop) {
    const arcHeight = 96;
    const midX = (sourceX + targetX) / 2;
    const topY = Math.min(sourceY, targetY) - arcHeight;
    edgePath = `M ${sourceX} ${sourceY} C ${sourceX + 70} ${topY}, ${targetX - 70} ${topY}, ${targetX} ${targetY}`;
    labelX = midX;
    labelY = topY + 14;
  } else if (isLoop) {
    const midX = (sourceX + targetX) / 2;
    const topY = Math.min(sourceY, targetY) - 84;
    edgePath = `M ${sourceX} ${sourceY} Q ${midX} ${topY}, ${targetX} ${targetY}`;
    labelX = midX;
    labelY = topY + 24;
  } else {
    [edgePath, labelX, labelY] = getBezierPath({
      sourceX,
      sourceY,
      sourcePosition,
      targetX,
      targetY,
      targetPosition,
      curvature: 0.25,
    });
  }

  const stroke = selected
    ? "hsl(var(--primary))"
    : edgeKind === "loop"
      ? "#fbbf24"
      : edgeKind === "match"
        ? "#a78bfa"
        : edgeKind === "rule"
          ? "#38bdf8"
          : "hsl(var(--muted-foreground))";

  const label = data?.label || (edgeKind === "edge" ? "next" : edgeKind);

  return (
    <>
      <BaseEdge
        id={id}
        path={edgePath}
        style={{
          stroke,
          strokeWidth: selected ? 2.2 : 1.5,
          strokeDasharray: isLoop ? "6 4" : undefined,
        }}
      />
      <EdgeLabelRenderer>
        <button
          type="button"
          style={{
            position: "absolute",
            transform: `translate(-50%, -50%) translate(${labelX}px,${labelY}px)`,
            pointerEvents: "all",
            zIndex: 25,
          }}
          data-testid={`route-edge-label-${data?.sourceUid ?? id}-${data?.targetUid ?? ""}`}
          onClick={(e) => {
            e.stopPropagation();
            if (data) data.onSelectEdge?.(data);
          }}
          className={`cursor-pointer rounded border px-1.5 py-0.5 font-mono text-[10px] transition-colors ${
            selected
              ? "border-primary bg-primary/20 text-foreground"
              : edgeKind === "loop"
                ? "border-amber-500/45 bg-background/95 text-amber-300"
                : edgeKind === "match"
                  ? "border-violet-500/40 bg-background/95 text-violet-300"
                  : edgeKind === "rule"
                    ? "border-sky-500/40 bg-background/95 text-sky-300"
                    : "border-border bg-background/90 text-muted-foreground hover:text-foreground"
          }`}
        >
          {label}
        </button>
      </EdgeLabelRenderer>
    </>
  );
}
