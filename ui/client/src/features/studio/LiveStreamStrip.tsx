import { ChevronDown, ChevronUp, Terminal } from "lucide-react";
import { useState } from "react";
import type { ExecutionFrame } from "../../contracts";
import { formatTimestamp } from "../../domain";

interface LiveStreamStripProps {
  frames: ExecutionFrame[];
}

export function LiveStreamStrip({ frames }: LiveStreamStripProps) {
  const [open, setOpen] = useState(false);

  return (
    <div
      data-testid="live-stream-strip"
      className="border-t border-border bg-surface text-xs"
    >
      <button
        type="button"
        onClick={() => setOpen((v) => !v)}
        className="flex w-full items-center justify-between px-3 py-1.5 font-mono text-[11px] text-muted-foreground hover:bg-accent/50 hover:text-foreground"
      >
        <span className="inline-flex items-center gap-1.5">
          <Terminal className="h-3.5 w-3.5 text-sky-400" />
          Live Stream Frames ({frames.length}) · DELTA / LATEST / DURABLE
        </span>
        {open ? <ChevronDown className="h-3.5 w-3.5" /> : <ChevronUp className="h-3.5 w-3.5" />}
      </button>

      {open && (
        <div className="max-h-40 overflow-y-auto border-t border-border bg-background px-3 py-2 font-mono text-[11px]">
          {frames.length === 0 ? (
            <p className="text-muted-foreground">Waiting for execution frames…</p>
          ) : (
            <div className="space-y-1">
              {frames.map((f) => (
                <div key={f.sequence} className="flex items-center gap-2">
                  <span className="text-muted-foreground">#{f.sequence}</span>
                  <span
                    className={`rounded border px-1 py-0 text-[9px] uppercase ${
                      f.delivery === "durable"
                        ? "border-emerald-500/30 text-emerald-400"
                        : f.delivery === "latest"
                          ? "border-sky-500/30 text-sky-300"
                          : "border-violet-500/30 text-violet-300"
                    }`}
                  >
                    {f.delivery}
                  </span>
                  <span className="text-foreground">{f.event_type}</span>
                  {f.occurrence_key && (
                    <span className="text-sky-300">{f.occurrence_key}</span>
                  )}
                  <span className="truncate text-muted-foreground">
                    {JSON.stringify(f.payload)}
                  </span>
                  {f.emitted_at_epoch_ms && (
                    <span className="ml-auto shrink-0 text-[10px] text-muted-foreground">
                      {formatTimestamp(f.emitted_at_epoch_ms)}
                    </span>
                  )}
                </div>
              ))}
            </div>
          )}
        </div>
      )}
    </div>
  );
}
