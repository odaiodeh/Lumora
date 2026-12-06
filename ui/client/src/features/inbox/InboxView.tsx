import { useState } from "react";
import { AlertTriangle, Check, FileCheck2, KeyRound, ShieldAlert, X } from "lucide-react";
import {
  isJsonObject,
  type ConnectionView,
  type DriftReport,
  type ExecutionApproval,
  type JsonObject,
  type ProgramDraft,
  type ReviewDecision,
  type ReviewRecord,
} from "../../contracts";
import { buildDefaultConfigFromSchema, extractSchemaFields } from "../../domain";
import { ConnectionStatusBadge } from "../shared/badges";
import { useControlPlane } from "../shared/ControlPlaneContext";
import { SchemaConfigForm } from "../shared/SchemaConfigForm";

interface InboxViewProps {
  approvals: ExecutionApproval[];
  reviews: ReviewRecord[];
  reviewsUnavailable?: string | null;
  connections: ConnectionView[];
  programs: ProgramDraft[];
  driftByProgram: Record<string, DriftReport>;
  onJumpToConnections: () => void;
  onJumpToProgram: (programId: string) => void;
  onRefreshAll: () => Promise<void>;
}

function hasSchemaProperties(schema: JsonObject): boolean {
  return isJsonObject(schema.properties) && Object.keys(schema.properties).length > 0;
}

export function InboxView({
  approvals,
  reviews,
  reviewsUnavailable = null,
  connections,
  programs,
  driftByProgram,
  onJumpToConnections,
  onJumpToProgram,
  onRefreshAll,
}: InboxViewProps) {
  const { client } = useControlPlane();
  const [commentById, setCommentById] = useState<Record<string, string>>({});
  const [reviewFormById, setReviewFormById] = useState<Record<string, JsonObject>>({});
  const [busyId, setBusyId] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);

  const pendingApprovals = approvals.filter((a) => a.status === "pending");
  const pendingReviews = reviews.filter((r) => r.status === "pending");
  const reauthConnections = connections.filter((c) => c.status === "needs_reauth");
  const driftedPrograms = programs.filter((p) => driftByProgram[p.program_id]?.has_drift);

  const handleResolveApproval = async (
    apr: ExecutionApproval,
    approved: boolean,
  ): Promise<void> => {
    const rowKey = `${apr.token_id}:${apr.approval_id}`;
    setBusyId(rowKey);
    setError(null);
    try {
      await client.resolveExecutionApproval(apr.execution_id, apr.approval_id, {
        approved,
        reason: commentById[rowKey] ?? "",
        token_id: apr.token_id,
      });
      await onRefreshAll();
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to resolve approval");
    } finally {
      setBusyId(null);
    }
  };

  const handleRespondReview = async (
    review: ReviewRecord,
    decision: ReviewDecision,
  ): Promise<void> => {
    setBusyId(review.review_id);
    setError(null);
    try {
      const schema = review.specification.response_schema;
      let payload: JsonObject;
      if (hasSchemaProperties(schema)) {
        const draft = reviewFormById[review.review_id] ?? buildDefaultConfigFromSchema(schema);
        const missing = extractSchemaFields(schema).filter(
          (f) => f.required && (draft[f.name] === undefined || draft[f.name] === ""),
        );
        if (missing.length > 0) {
          setError(`Required review fields missing: ${missing.map((m) => m.name).join(", ")}`);
          return;
        }
        payload = draft;
      } else {
        const comment = commentById[review.review_id]?.trim();
        payload = comment ? { comment } : {};
      }
      // Stable per-(review_id, revision) idempotency key across retries.
      const submissionKey = `ui:${review.review_id}:r${review.revision}`;
      await client.respondToReview(review.review_id, {
        key: submissionKey,
        expected_revision: review.revision,
        decision,
        data: payload,
      });
      await onRefreshAll();
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to submit human review");
    } finally {
      setBusyId(null);
    }
  };

  const totalPending =
    pendingApprovals.length +
    pendingReviews.length +
    reauthConnections.length +
    driftedPrograms.length;

  return (
    <div className="flex h-full flex-col overflow-hidden bg-background">
      <header className="flex h-12 shrink-0 items-center justify-between border-b border-border bg-surface px-4">
        <div className="flex items-center gap-2">
          <h1 className="text-sm font-medium text-foreground">Action Inbox</h1>
          <span className="rounded border border-border px-1.5 py-0.5 font-mono text-[10px] text-muted-foreground">
            {totalPending} open
          </span>
        </div>
      </header>

      <div className="flex-1 space-y-6 overflow-y-auto p-5">
        {error && (
          <div role="alert" className="rounded border border-rose-500/40 bg-rose-500/10 p-2.5 text-xs text-rose-300">
            {error}
          </div>
        )}

        <section className="space-y-2.5">
          <h2 className="flex items-center gap-1.5 font-mono text-[11px] uppercase tracking-wider text-amber-300">
            <ShieldAlert className="h-3.5 w-3.5" />
            Mediated Tool Approvals ({pendingApprovals.length})
          </h2>
          {pendingApprovals.length === 0 ? (
            <p className="text-xs text-muted-foreground">No pending mediated tool approvals.</p>
          ) : (
            <div className="divide-y divide-border rounded border border-border bg-surface">
              {pendingApprovals.map((apr) => {
                const rowKey = `${apr.token_id}:${apr.approval_id}`;
                return (
                  <div
                    key={rowKey}
                    data-testid={`inbox-approval-${apr.approval_id}`}
                    className="space-y-2 p-3.5"
                  >
                    <div className="flex flex-wrap items-center justify-between gap-2">
                      <div>
                        <span className="font-mono text-xs font-medium text-foreground">
                          {apr.request.action}
                        </span>
                        <span className="ml-2 font-mono text-[10px] text-muted-foreground">
                          {apr.execution_id} · {apr.call_key} · att#{apr.attempt}
                        </span>
                      </div>
                      <span className="rounded border border-rose-500/35 bg-rose-500/10 px-1.5 py-0.5 font-mono text-[10px] text-rose-300">
                        MEDIATED
                      </span>
                    </div>
                    <p className="text-xs text-muted-foreground">{apr.request.summary}</p>
                    <pre className="max-h-32 overflow-auto rounded border border-border bg-background p-2 font-mono text-[10px] text-muted-foreground">
                      {JSON.stringify(apr.request.arguments, null, 2)}
                    </pre>
                    <div className="flex flex-wrap items-center gap-2">
                      <input
                        type="text"
                        aria-label={`Reason for ${apr.approval_id}`}
                        placeholder="Audit reason…"
                        value={commentById[rowKey] ?? ""}
                        onChange={(e) =>
                          setCommentById((prev) => ({ ...prev, [rowKey]: e.target.value }))
                        }
                        className="min-w-[180px] flex-1 rounded border border-border bg-background px-2 py-1 font-mono text-xs text-foreground"
                      />
                      <button
                        type="button"
                        data-testid={`approve-tool-${apr.approval_id}`}
                        disabled={busyId === rowKey}
                        onClick={() => void handleResolveApproval(apr, true)}
                        className="inline-flex items-center gap-1 rounded border border-emerald-500/40 bg-emerald-500/15 px-2.5 py-1 text-xs font-medium text-emerald-300 hover:bg-emerald-500/25"
                      >
                        <Check className="h-3.5 w-3.5" />
                        Approve
                      </button>
                      <button
                        type="button"
                        data-testid={`deny-tool-${apr.approval_id}`}
                        disabled={busyId === rowKey}
                        onClick={() => void handleResolveApproval(apr, false)}
                        className="inline-flex items-center gap-1 rounded border border-rose-500/40 bg-rose-500/15 px-2.5 py-1 text-xs font-medium text-rose-300 hover:bg-rose-500/25"
                      >
                        <X className="h-3.5 w-3.5" />
                        Deny
                      </button>
                    </div>
                  </div>
                );
              })}
            </div>
          )}
        </section>

        <section className="space-y-2.5">
          <h2 className="flex items-center gap-1.5 font-mono text-[11px] uppercase tracking-wider text-violet-300">
            <FileCheck2 className="h-3.5 w-3.5" />
            Exact-Subject Human Reviews ({pendingReviews.length})
          </h2>
          {reviewsUnavailable ? (
            <div
              role="alert"
              data-testid="inbox-reviews-unavailable"
              className="rounded border border-amber-500/40 bg-amber-500/10 p-3 text-xs text-amber-300"
            >
              Human Review service unavailable: {reviewsUnavailable}
            </div>
          ) : pendingReviews.length === 0 ? (
            <p className="text-xs text-muted-foreground">No pending Human Reviews.</p>
          ) : (
            <div className="divide-y divide-border rounded border border-border bg-surface">
              {pendingReviews.map((rev) => {
                const usesSchemaForm = hasSchemaProperties(rev.specification.response_schema);
                const formValue =
                  reviewFormById[rev.review_id] ??
                  buildDefaultConfigFromSchema(rev.specification.response_schema);
                return (
                  <div
                    key={rev.review_id}
                    data-testid={`inbox-review-${rev.key}`}
                    className="space-y-2.5 p-3.5"
                  >
                    <div className="flex flex-wrap items-center justify-between gap-2">
                      <div>
                        <span className="text-xs font-medium text-foreground">
                          {rev.specification.prompt}
                        </span>
                        <div className="font-mono text-[10px] text-muted-foreground">
                          exec {rev.execution_id} · key {rev.key} · rev {rev.revision} · policy {rev.policy}
                        </div>
                      </div>
                      <span className="font-mono text-[10px] text-amber-300">
                        expires {new Date(rev.expires_at).toLocaleTimeString()}
                      </span>
                    </div>
                    <pre className="max-h-40 overflow-auto rounded border border-border bg-background p-2.5 font-mono text-[11px] text-foreground">
                      {JSON.stringify(rev.specification.subject, null, 2)}
                    </pre>
                    {usesSchemaForm ? (
                      <div className="rounded border border-border bg-background/60 p-2.5">
                        <SchemaConfigForm
                          schema={rev.specification.response_schema}
                          value={formValue}
                          onChange={(next) =>
                            setReviewFormById((prev) => ({ ...prev, [rev.review_id]: next }))
                          }
                        />
                      </div>
                    ) : (
                      <input
                        type="text"
                        aria-label={`Comment for review ${rev.key}`}
                        placeholder="Review comment (optional)…"
                        value={commentById[rev.review_id] ?? ""}
                        onChange={(e) =>
                          setCommentById((prev) => ({ ...prev, [rev.review_id]: e.target.value }))
                        }
                        className="w-full rounded border border-border bg-background px-2.5 py-1 text-xs text-foreground"
                      />
                    )}
                    <div className="flex flex-wrap items-center gap-2">
                      {rev.specification.decisions.includes("approve") && (
                        <button
                          type="button"
                          data-testid={`approve-review-${rev.key}`}
                          disabled={busyId === rev.review_id}
                          onClick={() => void handleRespondReview(rev, "approve")}
                          className="inline-flex items-center gap-1 rounded border border-emerald-500/40 bg-emerald-500/15 px-2.5 py-1 text-xs font-medium text-emerald-300 hover:bg-emerald-500/25"
                        >
                          <Check className="h-3.5 w-3.5" />
                          Approve
                        </button>
                      )}
                      {rev.specification.decisions.includes("reject") && (
                        <button
                          type="button"
                          data-testid={`reject-review-${rev.key}`}
                          disabled={busyId === rev.review_id}
                          onClick={() => void handleRespondReview(rev, "reject")}
                          className="inline-flex items-center gap-1 rounded border border-rose-500/40 bg-rose-500/15 px-2.5 py-1 text-xs font-medium text-rose-300 hover:bg-rose-500/25"
                        >
                          <X className="h-3.5 w-3.5" />
                          Reject
                        </button>
                      )}
                    </div>
                  </div>
                );
              })}
            </div>
          )}
        </section>

        {reauthConnections.length > 0 && (
          <section className="space-y-2.5">
            <h2 className="flex items-center gap-1.5 font-mono text-[11px] uppercase tracking-wider text-amber-300">
              <KeyRound className="h-3.5 w-3.5" />
              Connections Requiring Re-Authentication ({reauthConnections.length})
            </h2>
            <div className="divide-y divide-border rounded border border-border bg-surface">
              {reauthConnections.map((conn) => (
                <div key={conn.connection_id} className="flex items-center justify-between p-3">
                  <div>
                    <div className="flex items-center gap-2">
                      <span className="text-xs font-medium text-foreground">{conn.display_name}</span>
                      <ConnectionStatusBadge status={conn.status} />
                    </div>
                    <div className="font-mono text-[10px] text-muted-foreground">
                      {conn.provider_key} · {conn.reauth_reason ?? "Refresh token revoked"}
                    </div>
                  </div>
                  <button
                    type="button"
                    onClick={onJumpToConnections}
                    className="rounded border border-amber-500/40 bg-amber-500/15 px-2.5 py-1 text-xs text-amber-300 hover:bg-amber-500/25"
                  >
                    Reconnect
                  </button>
                </div>
              ))}
            </div>
          </section>
        )}

        {driftedPrograms.length > 0 && (
          <section className="space-y-2.5">
            <h2 className="flex items-center gap-1.5 font-mono text-[11px] uppercase tracking-wider text-rose-300">
              <AlertTriangle className="h-3.5 w-3.5" />
              Program Revisions With Drift ({driftedPrograms.length})
            </h2>
            <div className="divide-y divide-border rounded border border-border bg-surface">
              {driftedPrograms.map((prog) => {
                const rep = driftByProgram[prog.program_id]!;
                return (
                  <div key={prog.program_id} className="flex items-center justify-between p-3">
                    <div>
                      <div className="text-xs font-medium text-foreground">
                        {prog.name} <span className="font-mono text-muted-foreground">@r{rep.revision}</span>
                      </div>
                      <div className="font-mono text-[10px] text-muted-foreground">
                        {rep.items.length} drift item(s) ·{" "}
                        {rep.has_breaking_drift ? "Breaking (Republish required)" : "Advisory"}
                      </div>
                    </div>
                    <button
                      type="button"
                      onClick={() => onJumpToProgram(prog.program_id)}
                      className="rounded border border-border px-2.5 py-1 text-xs text-foreground hover:bg-accent"
                    >
                      Open in Studio
                    </button>
                  </div>
                );
              })}
            </div>
          </section>
        )}
      </div>
    </div>
  );
}
