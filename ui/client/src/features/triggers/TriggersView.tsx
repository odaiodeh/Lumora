import { useEffect, useState } from "react";
import { Pause, Play, Plus, Send, Trash2, Zap } from "lucide-react";
import type { EventSource, ProgramDraft, SubscriptionView } from "../../contracts";
import { useControlPlane } from "../shared/ControlPlaneContext";

interface TriggersViewProps {
  programs: ProgramDraft[];
  subscriptions: SubscriptionView[];
  onRefreshAll: () => Promise<void>;
  onOpenExecution: (programId: string, executionId: string) => void;
}

const INPUT_CLS =
  "w-full rounded border border-border bg-background px-2.5 py-1.5 font-mono text-xs text-foreground focus:border-primary focus:outline-none";

function defaultServicePrincipal(ownerId?: string): string {
  if (!ownerId) return "svc:trigger";
  const idx = ownerId.indexOf(":");
  const slug = idx >= 0 ? ownerId.slice(idx + 1) : ownerId;
  return slug ? `svc:${slug}:trigger` : "svc:trigger";
}

export function TriggersView({
  programs,
  subscriptions,
  onRefreshAll,
  onOpenExecution,
}: TriggersViewProps) {
  const { client } = useControlPlane();
  const published = programs.filter((p) => p.latest_revision !== null && p.latest_revision !== undefined);

  const [name, setName] = useState("");
  const [kind, setKind] = useState<"cron" | "webhook" | "stream">("cron");
  const [cronExpr, setCronExpr] = useState("*/15 * * * *");
  const [webhookSlug, setWebhookSlug] = useState("release-hook");
  const [webhookSecret, setWebhookSecret] = useState("");
  const [streamKey, setStreamKey] = useState("events.build");
  const [streamTopic, setStreamTopic] = useState("completed");
  const [programId, setProgramId] = useState(published[0]?.program_id ?? "");
  const [servicePrincipalId, setServicePrincipalId] = useState(() =>
    defaultServicePrincipal(published[0]?.owner_id),
  );
  const [busy, setBusy] = useState(false);
  const [notice, setNotice] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);

  const selectedProgram = published.find((p) => p.program_id === programId) ?? published[0] ?? null;

  useEffect(() => {
    if (selectedProgram?.owner_id && servicePrincipalId === "svc:trigger") {
      setServicePrincipalId(defaultServicePrincipal(selectedProgram.owner_id));
    }
  }, [selectedProgram?.owner_id, servicePrincipalId]);

  const handleCreate = async (): Promise<void> => {
    if (!selectedProgram?.latest_revision) {
      setError("Publish a Program revision before attaching a Subscription Trigger.");
      return;
    }
    if (!name.trim()) {
      setError("Subscription name is required");
      return;
    }
    const eventSource: EventSource =
      kind === "cron"
        ? { kind: "cron", cron_expression: cronExpr.trim(), timezone: "UTC" }
        : kind === "webhook"
          ? { kind: "webhook", path_slug: webhookSlug.trim(), signature_header: "X-Lumora-Signature-256" }
          : { kind: "stream", stream_key: streamKey.trim(), topic: streamTopic.trim(), consumer_group: "lumora" };

    setBusy(true);
    setError(null);
    setNotice(null);
    try {
      await client.createSubscription({
        name: name.trim(),
        event_source: eventSource,
        program_id: selectedProgram.program_id,
        program_revision: selectedProgram.latest_revision,
        run_as: {
          principal_id: servicePrincipalId.trim(),
          tenant_id: "default",
          display_name: name.trim(),
        },
        webhook_secret: kind === "webhook" && webhookSecret.trim() ? webhookSecret.trim() : undefined,
      });
      setName("");
      setWebhookSecret("");
      setNotice("Subscription created");
      await onRefreshAll();
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to create subscription");
    } finally {
      setBusy(false);
    }
  };

  const handleTestDispatch = async (sub: SubscriptionView): Promise<void> => {
    setBusy(true);
    setError(null);
    setNotice(null);
    try {
      const eventId = `ui-test-${Date.now()}`;
      const res = await client.dispatchSubscription(sub.subscription_id, {
        event_id: eventId,
        payload: { trigger: sub.name, source: sub.event_source.kind },
      });
      setNotice(`Dispatched ${res.admission.execution_id} (idempotency: ${res.idempotency_key})`);
      await onRefreshAll();
      onOpenExecution(sub.program_id, res.admission.execution_id);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Dispatch failed");
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className="flex h-full flex-col overflow-hidden bg-background">
      <header className="flex h-12 shrink-0 items-center justify-between border-b border-border bg-surface px-4">
        <div className="flex items-center gap-2">
          <Zap className="h-4 w-4 text-primary" />
          <h1 className="text-sm font-medium text-foreground">Triggers & Subscriptions</h1>
          <span className="font-mono text-[10px] text-muted-foreground">
            ({subscriptions.length})
          </span>
        </div>
      </header>

      <div className="grid flex-1 grid-cols-1 gap-5 overflow-y-auto p-5 lg:grid-cols-[1fr_380px]">
        <div className="space-y-3">
          {notice && (
            <div role="status" className="rounded border border-emerald-500/35 bg-emerald-500/10 p-2.5 font-mono text-xs text-emerald-300">
              {notice}
            </div>
          )}
          {error && (
            <div role="alert" className="rounded border border-rose-500/40 bg-rose-500/10 p-2.5 text-xs text-rose-300">
              {error}
            </div>
          )}

          <div className="divide-y divide-border rounded border border-border bg-surface">
            {subscriptions.length === 0 ? (
              <p className="p-4 text-xs text-muted-foreground">
                No Subscriptions configured yet. Bind a cron, HMAC webhook, or stream source to a pinned Program@rev on the right.
              </p>
            ) : (
              subscriptions.map((sub) => (
                <div
                  key={sub.subscription_id}
                  data-testid={`subscription-row-${sub.name}`}
                  className="flex flex-wrap items-center justify-between gap-3 px-3.5 py-3"
                >
                  <div className="min-w-0 space-y-0.5">
                    <div className="flex items-center gap-2">
                      <span className="text-xs font-medium text-foreground">{sub.name}</span>
                      <span className="rounded border border-border px-1.5 py-0.5 font-mono text-[10px] uppercase text-sky-300">
                        {sub.event_source.kind}
                      </span>
                      <span
                        className={`rounded border px-1.5 py-0.5 font-mono text-[10px] uppercase ${
                          sub.status === "active"
                            ? "border-emerald-500/30 bg-emerald-500/10 text-emerald-400"
                            : "border-amber-500/30 bg-amber-500/10 text-amber-300"
                        }`}
                      >
                        {sub.status}
                      </span>
                    </div>
                    <div className="font-mono text-[10px] text-muted-foreground">
                      {sub.event_source.kind === "cron"
                        ? `${sub.event_source.cron_expression} (${sub.event_source.timezone})`
                        : sub.event_source.kind === "webhook"
                          ? `/api/subscriptions/webhooks/${sub.event_source.path_slug}${sub.has_webhook_secret ? " · HMAC sealed" : ""}`
                          : `${sub.event_source.stream_key}/${sub.event_source.topic}`}
                      {" · "}run_as {sub.run_as.principal_id} · @r{sub.program_revision}
                    </div>
                  </div>

                  <div className="flex items-center gap-1.5">
                    <button
                      type="button"
                      data-testid={`dispatch-sub-${sub.name}`}
                      disabled={busy || sub.status !== "active"}
                      onClick={() => void handleTestDispatch(sub)}
                      className="inline-flex items-center gap-1 rounded border border-primary/40 bg-primary/15 px-2 py-1 text-xs font-medium text-primary hover:bg-primary/25 disabled:opacity-40"
                    >
                      <Send className="h-3 w-3" />
                      Test Dispatch
                    </button>
                    <button
                      type="button"
                      disabled={busy}
                      onClick={async () => {
                        const nextStatus = sub.status === "active" ? "paused" : "active";
                        await client.updateSubscriptionStatus(sub.subscription_id, nextStatus, sub.version);
                        await onRefreshAll();
                      }}
                      className="inline-flex items-center gap-1 rounded border border-border px-2 py-1 text-xs text-foreground hover:bg-accent"
                    >
                      {sub.status === "active" ? <Pause className="h-3 w-3" /> : <Play className="h-3 w-3" />}
                      {sub.status === "active" ? "Pause" : "Resume"}
                    </button>
                    <button
                      type="button"
                      aria-label={`Delete subscription ${sub.name}`}
                      onClick={async () => {
                        await client.deleteSubscription(sub.subscription_id, sub.version);
                        await onRefreshAll();
                      }}
                      className="rounded p-1.5 text-muted-foreground hover:bg-rose-500/10 hover:text-rose-400"
                    >
                      <Trash2 className="h-3.5 w-3.5" />
                    </button>
                  </div>
                </div>
              ))
            )}
          </div>
        </div>

        <section className="space-y-3 rounded border border-border bg-surface p-4 self-start">
          <h2 className="border-b border-border pb-2 text-xs font-semibold text-foreground">
            Create Subscription Trigger
          </h2>

          <div className="space-y-1">
            <label htmlFor="sub-name" className="text-[11px] font-medium text-foreground">
              Name
            </label>
            <input
              id="sub-name"
              type="text"
              placeholder="e.g. Nightly Audit"
              value={name}
              onChange={(e) => setName(e.target.value)}
              className={INPUT_CLS}
            />
          </div>

          <div className="space-y-1">
            <label htmlFor="sub-kind" className="text-[11px] font-medium text-foreground">
              EventSource Kind
            </label>
            <select
              id="sub-kind"
              value={kind}
              onChange={(e) => setKind(e.target.value as "cron" | "webhook" | "stream")}
              className={INPUT_CLS}
            >
              <option value="cron">cron</option>
              <option value="webhook">webhook (HMAC-SHA256)</option>
              <option value="stream">stream</option>
            </select>
          </div>

          {kind === "cron" && (
            <div className="space-y-1">
              <label htmlFor="sub-cron" className="text-[11px] font-medium text-foreground">
                5-Field Cron Expression (UTC)
              </label>
              <input
                id="sub-cron"
                type="text"
                value={cronExpr}
                onChange={(e) => setCronExpr(e.target.value)}
                className={INPUT_CLS}
              />
            </div>
          )}

          {kind === "webhook" && (
            <div className="space-y-2">
              <div className="space-y-1">
                <label htmlFor="sub-slug" className="text-[11px] font-medium text-foreground">
                  Webhook Path Slug
                </label>
                <input
                  id="sub-slug"
                  type="text"
                  value={webhookSlug}
                  onChange={(e) => setWebhookSlug(e.target.value)}
                  className={INPUT_CLS}
                />
              </div>
              <div className="space-y-1">
                <label htmlFor="sub-secret" className="text-[11px] font-medium text-foreground">
                  HMAC-SHA256 Secret (required)
                </label>
                <input
                  id="sub-secret"
                  type="password"
                  value={webhookSecret}
                  onChange={(e) => setWebhookSecret(e.target.value)}
                  className={INPUT_CLS}
                />
              </div>
            </div>
          )}

          {kind === "stream" && (
            <div className="grid grid-cols-2 gap-2">
              <div className="space-y-1">
                <label htmlFor="sub-stream-key" className="text-[11px] font-medium text-foreground">
                  Stream Key
                </label>
                <input
                  id="sub-stream-key"
                  type="text"
                  value={streamKey}
                  onChange={(e) => setStreamKey(e.target.value)}
                  className={INPUT_CLS}
                />
              </div>
              <div className="space-y-1">
                <label htmlFor="sub-stream-topic" className="text-[11px] font-medium text-foreground">
                  Topic
                </label>
                <input
                  id="sub-stream-topic"
                  type="text"
                  value={streamTopic}
                  onChange={(e) => setStreamTopic(e.target.value)}
                  className={INPUT_CLS}
                />
              </div>
            </div>
          )}

          <div className="space-y-1">
            <label htmlFor="sub-program" className="text-[11px] font-medium text-foreground">
              Pinned Program@rev
            </label>
            <select
              id="sub-program"
              value={selectedProgram?.program_id ?? ""}
              onChange={(e) => setProgramId(e.target.value)}
              className={INPUT_CLS}
            >
              {published.length === 0 && <option value="">No published Programs</option>}
              {published.map((p) => (
                <option key={p.program_id} value={p.program_id}>
                  {p.name} @r{p.latest_revision}
                </option>
              ))}
            </select>
          </div>

          <div className="space-y-1">
            <label htmlFor="sub-principal" className="text-[11px] font-medium text-foreground">
              ServicePrincipal (`run_as`, `svc:*`)
            </label>
            <input
              id="sub-principal"
              type="text"
              value={servicePrincipalId}
              onChange={(e) => setServicePrincipalId(e.target.value)}
              className={INPUT_CLS}
            />
          </div>

          <button
            type="button"
            data-testid="create-subscription-btn"
            disabled={busy || published.length === 0}
            onClick={() => void handleCreate()}
            className="inline-flex w-full items-center justify-center gap-1.5 rounded bg-primary px-3 py-1.5 text-xs font-medium text-primary-foreground hover:opacity-90 disabled:opacity-40"
          >
            <Plus className="h-3.5 w-3.5" />
            Create Subscription
          </button>
        </section>
      </div>
    </div>
  );
}
