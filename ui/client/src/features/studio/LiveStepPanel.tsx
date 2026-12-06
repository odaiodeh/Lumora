import { useState } from "react";
import { Check, ShieldAlert, X } from "lucide-react";
import type { ExecutionApproval, StepOccurrence } from "../../contracts";
import { RunStatusBadge } from "../shared/badges";

interface LiveStepPanelProps {
  stepOccurrences: StepOccurrence[];
  stepApprovals: ExecutionApproval[];
  onResolveApproval: (
    approvalId: string,
    tokenId: string,
    approved: boolean,
    reason: string,
  ) => Promise<void>;
}

const INPUT_CLS =
  "w-full rounded border border-border bg-background px-2 py-1 font-mono text-[11px] text-foreground focus:border-primary focus:outline-none";

export function LiveStepPanel({
  stepOccurrences,
  stepApprovals,
  onResolveApproval,
}: LiveStepPanelProps) {
  const [approvalReason, setApprovalReason] = useState("");
  const [resolvingId, setResolvingId] = useState<string | null>(null);

  return (
    <div className="space-y-3">
      {stepApprovals.length > 0 && (
        <div
          data-testid="inspector-approvals"
          className="space-y-2 rounded border border-amber-500/40 bg-amber-500/10 p-2.5"
        >
          <div className="flex items-center gap-1.5 text-xs font-medium text-amber-300">
            <ShieldAlert className="h-3.5 w-3.5" />
            Mediated Tool Approval
          </div>
          {stepApprovals.map((apr) => {
            const rowKey = `${apr.token_id}:${apr.approval_id}`;
            return (
              <div
                key={rowKey}
                className="space-y-2 rounded border border-border bg-surface p-2"
              >
                <div className="font-mono text-[11px] font-medium text-foreground">
                  {apr.request.action}
                </div>
                <p className="text-xs text-muted-foreground">{apr.request.summary}</p>
                <pre className="max-h-24 overflow-auto rounded bg-background p-1.5 font-mono text-[10px] text-muted-foreground">
                  {JSON.stringify(apr.request.arguments, null, 2)}
                </pre>
                {apr.status === "pending" ? (
                  <div className="space-y-1.5">
                    <input
                      type="text"
                      aria-label="Approval reason"
                      placeholder="Optional audit reason…"
                      value={approvalReason}
                      onChange={(e) => setApprovalReason(e.target.value)}
                      className={INPUT_CLS}
                    />
                    <div className="flex items-center gap-1.5">
                      <button
                        type="button"
                        data-testid={`inspector-approve-${apr.approval_id}`}
                        disabled={resolvingId === rowKey}
                        onClick={async () => {
                          setResolvingId(rowKey);
                          try {
                            await onResolveApproval(
                              apr.approval_id,
                              apr.token_id,
                              true,
                              approvalReason,
                            );
                            setApprovalReason("");
                          } finally {
                            setResolvingId(null);
                          }
                        }}
                        className="inline-flex flex-1 items-center justify-center gap-1 rounded border border-emerald-500/40 bg-emerald-500/15 px-2 py-1 text-xs font-medium text-emerald-300 hover:bg-emerald-500/25"
                      >
                        <Check className="h-3 w-3" />
                        Approve
                      </button>
                      <button
                        type="button"
                        data-testid={`inspector-deny-${apr.approval_id}`}
                        disabled={resolvingId === rowKey}
                        onClick={async () => {
                          setResolvingId(rowKey);
                          try {
                            await onResolveApproval(
                              apr.approval_id,
                              apr.token_id,
                              false,
                              approvalReason,
                            );
                            setApprovalReason("");
                          } finally {
                            setResolvingId(null);
                          }
                        }}
                        className="inline-flex flex-1 items-center justify-center gap-1 rounded border border-rose-500/40 bg-rose-500/15 px-2 py-1 text-xs font-medium text-rose-300 hover:bg-rose-500/25"
                      >
                        <X className="h-3 w-3" />
                        Deny
                      </button>
                    </div>
                  </div>
                ) : apr.status === "expired" ? (
                  <div className="font-mono text-[10px] text-zinc-400">
                    Expired (attempt no longer active)
                  </div>
                ) : (
                  <div className="font-mono text-[10px] text-muted-foreground">
                    Decided: {apr.decision?.approved ? "APPROVED" : "DENIED"}
                    {apr.decision?.reason ? ` — ${apr.decision.reason}` : ""}
                  </div>
                )}
              </div>
            );
          })}
        </div>
      )}

      <div className="space-y-1.5 border-b border-border pb-3">
        <div className="font-mono text-[10px] uppercase tracking-wider text-muted-foreground">
          Occurrences ({stepOccurrences.length})
        </div>
        {stepOccurrences.length === 0 ? (
          <p className="text-xs text-muted-foreground">Not executed yet.</p>
        ) : (
          <div className="space-y-1">
            {stepOccurrences.map((occ) => (
              <div
                key={`${occ.occurrence_key}-${occ.cursor}`}
                className="flex items-center justify-between rounded border border-border bg-background px-2 py-1 font-mono text-[11px]"
              >
                <span>
                  {occ.occurrence_key}{" "}
                  <span className="text-muted-foreground">att#{occ.attempt}</span>
                </span>
                <RunStatusBadge status={occ.status} />
              </div>
            ))}
          </div>
        )}
      </div>
    </div>
  );
}
