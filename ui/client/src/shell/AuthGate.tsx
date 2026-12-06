import { Lock, RefreshCw } from "lucide-react";

interface AuthGateProps {
  detail?: string | null;
  onRetry: () => void;
}

export function AuthGate({ detail, onRetry }: AuthGateProps) {
  const loginUrl = `/identity/api/login?next=${encodeURIComponent(window.location.pathname + window.location.search)}`;

  return (
    <div
      data-testid="studio-auth-gate"
      className="flex h-screen w-screen items-center justify-center bg-background p-6 text-foreground"
    >
      <div className="w-full max-w-sm space-y-4 rounded-md border border-border bg-surface p-6">
        <div className="flex items-center gap-2.5">
          <div className="flex h-8 w-8 items-center justify-center rounded border border-primary/30 bg-primary/10 text-primary">
            <Lock className="h-4 w-4" />
          </div>
          <div>
            <h1 className="text-sm font-semibold text-foreground">Session Required</h1>
            <p className="font-mono text-[11px] text-muted-foreground">
              Lumora Control Plane · 401 Unauthorized
            </p>
          </div>
        </div>

        <p className="text-xs leading-relaxed text-muted-foreground">
          {detail || "Your session is missing or expired. Sign in through the Lumora Identity Service to open Studio."}
        </p>

        <div className="flex items-center gap-2 pt-1">
          <a
            href={loginUrl}
            data-testid="auth-signin-link"
            className="inline-flex flex-1 items-center justify-center rounded bg-primary px-3 py-1.5 text-xs font-medium text-primary-foreground hover:opacity-90"
          >
            Sign in with Identity
          </a>
          <button
            type="button"
            data-testid="auth-retry-btn"
            onClick={onRetry}
            className="inline-flex items-center gap-1 rounded border border-border px-3 py-1.5 text-xs text-muted-foreground hover:bg-accent hover:text-foreground"
          >
            <RefreshCw className="h-3.5 w-3.5" />
            Retry
          </button>
        </div>
      </div>
    </div>
  );
}
