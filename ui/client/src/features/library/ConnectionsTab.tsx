import { useState } from "react";
import { ExternalLink, KeyRound, Link2, RefreshCw, ShieldOff, Trash2 } from "lucide-react";
import type { ConnectionView, OAuthAppView, OAuthStartResult } from "../../contracts";
import { ConnectionStatusBadge } from "../shared/badges";
import { useControlPlane } from "../shared/ControlPlaneContext";

interface ConnectionsTabProps {
  oauthApps: OAuthAppView[];
  connections: ConnectionView[];
  onRefresh: () => Promise<void>;
}

export function ConnectionsTab({ oauthApps, connections, onRefresh }: ConnectionsTabProps) {
  const { client } = useControlPlane();
  const [pendingStart, setPendingStart] = useState<OAuthStartResult | null>(null);
  const [authCode, setAuthCode] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const handleStart = async (
    providerKey: string,
    reauthorizeConnectionId?: string,
  ): Promise<void> => {
    setBusy(true);
    setError(null);
    try {
      const started = await client.startOAuth({
        provider_key: providerKey,
        reauthorize_connection_id: reauthorizeConnectionId,
      });
      setPendingStart(started);
      setAuthCode("");
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to start OAuth 3LO");
    } finally {
      setBusy(false);
    }
  };

  const handleComplete = async (): Promise<void> => {
    if (!pendingStart || !authCode.trim()) return;
    setBusy(true);
    setError(null);
    try {
      await client.completeOAuth({ state: pendingStart.state, code: authCode.trim() });
      setPendingStart(null);
      setAuthCode("");
      await onRefresh();
    } catch (err) {
      setError(err instanceof Error ? err.message : "OAuth callback exchange failed");
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className="space-y-6">
      {error && (
        <div role="alert" className="rounded border border-rose-500/40 bg-rose-500/10 p-2.5 text-xs text-rose-300">
          {error}
        </div>
      )}

      {pendingStart && (
        <div
          data-testid="oauth-callback-panel"
          className="space-y-2.5 rounded border border-violet-500/40 bg-violet-500/10 p-3.5"
        >
          <div className="flex items-center justify-between">
            <span className="font-mono text-xs font-medium text-violet-200">
              OAuth 3LO Authorization Started · {pendingStart.provider_key}
            </span>
            <a
              href={pendingStart.authorize_url}
              target="_blank"
              rel="noreferrer"
              className="inline-flex items-center gap-1 font-mono text-[11px] text-sky-300 underline"
            >
              Open IdP Consent
              <ExternalLink className="h-3 w-3" />
            </a>
          </div>
          <div className="flex flex-wrap items-center gap-2">
            <input
              type="text"
              aria-label="OAuth authorization code"
              data-testid="oauth-code-input"
              placeholder="Paste authorization code from callback…"
              value={authCode}
              onChange={(e) => setAuthCode(e.target.value)}
              className="flex-1 min-w-[220px] rounded border border-border bg-background px-2.5 py-1.5 font-mono text-xs text-foreground"
            />
            <button
              type="button"
              data-testid="complete-oauth-btn"
              disabled={busy || !authCode.trim()}
              onClick={() => void handleComplete()}
              className="rounded bg-primary px-3 py-1.5 text-xs font-medium text-primary-foreground hover:opacity-90 disabled:opacity-50"
            >
              Complete Connect
            </button>
          </div>
        </div>
      )}

      <section className="space-y-2">
        <h3 className="font-mono text-[11px] uppercase tracking-wider text-muted-foreground">
          Registered OAuth 3LO Apps ({oauthApps.length})
        </h3>
        {oauthApps.length === 0 ? (
          <p className="text-xs text-muted-foreground">
            No OAuth 3LO providers registered in Control Plane.
          </p>
        ) : (
          <div className="divide-y divide-border rounded border border-border bg-surface">
            {oauthApps.map((app) => (
              <div key={app.provider_key} className="flex items-center justify-between gap-3 px-3.5 py-2.5">
                <div className="min-w-0">
                  <div className="flex items-center gap-2">
                    <KeyRound className="h-3.5 w-3.5 text-violet-300" />
                    <span className="text-xs font-medium text-foreground">{app.display_name}</span>
                    <span className="font-mono text-[10px] text-muted-foreground">
                      {app.provider_key}
                    </span>
                  </div>
                  <div className="mt-0.5 font-mono text-[10px] text-muted-foreground">
                    scopes: {app.default_scopes.join(", ") || "default"} · OWNER / CALLER principal modes supported
                  </div>
                </div>
                <button
                  type="button"
                  data-testid={`connect-oauth-${app.provider_key}`}
                  disabled={busy}
                  onClick={() => void handleStart(app.provider_key)}
                  className="inline-flex items-center gap-1.5 rounded border border-primary/40 bg-primary/15 px-2.5 py-1 text-xs font-medium text-primary hover:bg-primary/25"
                >
                  <Link2 className="h-3.5 w-3.5" />
                  Connect
                </button>
              </div>
            ))}
          </div>
        )}
      </section>

      <section className="space-y-2">
        <h3 className="font-mono text-[11px] uppercase tracking-wider text-muted-foreground">
          My Connections ({connections.length})
        </h3>
        {connections.length === 0 ? (
          <p className="text-xs text-muted-foreground">
            No OAuth connections saved yet. Refresh tokens remain strictly inside the Control Plane CredentialBroker.
          </p>
        ) : (
          <div className="divide-y divide-border rounded border border-border bg-surface">
            {connections.map((conn) => (
              <div
                key={conn.connection_id}
                data-testid={`connection-row-${conn.provider_key}`}
                className="flex flex-wrap items-center justify-between gap-3 px-3.5 py-2.5"
              >
                <div className="min-w-0 space-y-0.5">
                  <div className="flex items-center gap-2">
                    <span className="text-xs font-medium text-foreground">{conn.display_name}</span>
                    <ConnectionStatusBadge status={conn.status} />
                    <span className="font-mono text-[10px] text-muted-foreground">
                      grant v{conn.grant_version} · rot#{conn.rotation_generation}
                    </span>
                  </div>
                  <div className="font-mono text-[10px] text-muted-foreground">
                    {conn.provider_key} · scopes: {conn.scopes.join(", ") || "none"}
                    {conn.reauth_reason ? ` · reason: ${conn.reauth_reason}` : ""}
                  </div>
                </div>

                <div className="flex items-center gap-1.5">
                  <button
                    type="button"
                    onClick={() => void handleStart(conn.provider_key, conn.connection_id)}
                    className="inline-flex items-center gap-1 rounded border border-border px-2 py-1 text-xs text-foreground hover:bg-accent"
                  >
                    <RefreshCw className="h-3 w-3" />
                    Reauthorize
                  </button>
                  {conn.status !== "revoked" && (
                    <button
                      type="button"
                      onClick={async () => {
                        await client.revokeConnection(conn.connection_id);
                        await onRefresh();
                      }}
                      className="inline-flex items-center gap-1 rounded border border-amber-500/35 bg-amber-500/10 px-2 py-1 text-xs text-amber-300 hover:bg-amber-500/20"
                    >
                      <ShieldOff className="h-3 w-3" />
                      Revoke
                    </button>
                  )}
                  <button
                    type="button"
                    aria-label={`Delete connection ${conn.display_name}`}
                    onClick={async () => {
                      await client.deleteConnection(conn.connection_id);
                      await onRefresh();
                    }}
                    className="rounded p-1.5 text-muted-foreground hover:bg-rose-500/10 hover:text-rose-400"
                  >
                    <Trash2 className="h-3.5 w-3.5" />
                  </button>
                </div>
              </div>
            ))}
          </div>
        )}
      </section>
    </div>
  );
}
