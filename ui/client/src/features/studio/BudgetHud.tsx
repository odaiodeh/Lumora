import { useEffect, useState } from "react";
import { AlertTriangle, Clock, Coins, RefreshCw, Wifi, WifiOff } from "lucide-react";
import type { AdmissionRecord, BudgetScopeSnapshot } from "../../contracts";
import { formatDeadlineCountdown, formatMicroUsd, formatTokens } from "../../domain";
import type { StreamConnectionState } from "../../ports";

interface BudgetHudProps {
  admission: AdmissionRecord | null;
  scopes: BudgetScopeSnapshot[];
  budgetError?: string | null;
  connectionState: StreamConnectionState;
  cursor: number;
  occurrenceCursor?: number;
  lastError: string | null;
  onResync: () => void;
}

export function BudgetHud({
  admission,
  scopes,
  budgetError = null,
  connectionState,
  cursor,
  occurrenceCursor = 0,
  lastError,
  onResync,
}: BudgetHudProps) {
  const [nowMs, setNowMs] = useState(() => Date.now());

  useEffect(() => {
    const id = setInterval(() => setNowMs(Date.now()), 1000);
    return () => clearInterval(id);
  }, []);

  const targetScopeId = admission?.budget?.scope_ids[0] ?? null;
  const primaryScope = targetScopeId
    ? scopes.find((s) => s.scope.scope_id === targetScopeId) ?? null
    : null;
  const budgetUnavailable = Boolean(budgetError) || (targetScopeId !== null && primaryScope === null);
  const spentMicro = primaryScope?.spent_microusd ?? 0;
  const reservedMicro = primaryScope?.reserved_microusd ?? 0;
  const maxCostMicro = primaryScope?.scope.max_cost_microusd ?? null;
  const spentTokens = primaryScope?.spent_tokens ?? 0;
  const reservedTokens = primaryScope?.reserved_tokens ?? 0;
  const maxTokens = primaryScope?.scope.max_tokens ?? null;
  const deadlineMs =
    primaryScope?.scope.deadline_epoch_ms ?? admission?.budget?.deadline_epoch_ms ?? null;
  const exhaustionMode =
    primaryScope?.scope.exhaustion_mode ??
    admission?.budget?.effective_exhaustion_mode ??
    "fail_fast";

  const hasHold = !budgetUnavailable && (reservedMicro > 0 || reservedTokens > 0);
  const needsResync =
    connectionState === "gap_detected" ||
    connectionState === "disconnected" ||
    connectionState === "reconnecting";

  return (
    <div
      data-testid="live-budget-hud"
      className="flex flex-wrap items-center gap-2 rounded-md border border-border bg-surface/95 px-3 py-2 text-xs backdrop-blur"
    >
      {budgetUnavailable ? (
        <span
          data-testid="budget-unavailable-badge"
          role="alert"
          title={budgetError ?? "Configured budget scope missing from ledger"}
          className="inline-flex items-center gap-1 rounded border border-amber-500/40 bg-amber-500/15 px-1.5 py-0.5 font-mono text-[10px] text-amber-300"
        >
          <AlertTriangle className="h-3 w-3" />
          Budget unavailable
        </span>
      ) : (
        <>
          <div className="flex items-center gap-1.5 font-mono">
            <Coins className="h-3.5 w-3.5 text-emerald-400" />
            <span className="text-foreground">{formatMicroUsd(spentMicro)}</span>
            {maxCostMicro !== null && (
              <span className="text-muted-foreground">/ {formatMicroUsd(maxCostMicro)}</span>
            )}
          </div>

          {hasHold && (
            <span
              data-testid="budget-hold-badge"
              className="inline-flex items-center gap-1 rounded border border-amber-500/40 bg-amber-500/15 px-1.5 py-0.5 font-mono text-[10px] text-amber-300"
              title="Conservative reserved or OUTCOME_UNKNOWN hold"
            >
              <AlertTriangle className="h-3 w-3" />
              HOLD {formatMicroUsd(reservedMicro)}
            </span>
          )}

          <span className="text-border">|</span>

          <div className="font-mono text-[11px] text-muted-foreground">
            tok <span className="text-foreground">{formatTokens(spentTokens + reservedTokens)}</span>
            {maxTokens !== null && <span>/{formatTokens(maxTokens)}</span>}
          </div>
        </>
      )}

      {admission?.work_limits?.max_dispatches !== null &&
        admission?.work_limits?.max_dispatches !== undefined && (
          <span className="font-mono text-[10px] text-muted-foreground">
            work≤{admission.work_limits.max_dispatches}
          </span>
        )}

      <span className="text-border">|</span>

      <div className="flex items-center gap-1 font-mono text-[11px] text-muted-foreground">
        <Clock className="h-3 w-3" />
        <span>{formatDeadlineCountdown(deadlineMs, nowMs)}</span>
      </div>

      <span
        className={`rounded border px-1.5 py-0.5 font-mono text-[10px] uppercase ${
          exhaustionMode === "fail_fast"
            ? "border-rose-500/35 bg-rose-500/10 text-rose-300"
            : "border-sky-500/35 bg-sky-500/10 text-sky-300"
        }`}
      >
        {exhaustionMode}
      </span>

      <span className="text-border">|</span>

      <div className="flex items-center gap-1.5 font-mono text-[10px]">
        {connectionState === "connected" ? (
          <span className="inline-flex items-center gap-1 text-emerald-400">
            <Wifi className="h-3 w-3" />
            cursor #{cursor}
            {occurrenceCursor > 0 && (
              <span className="text-muted-foreground">· occ #{occurrenceCursor}</span>
            )}
          </span>
        ) : (
          <span
            role="alert"
            className="inline-flex items-center gap-1 text-amber-300"
            title={lastError ?? undefined}
          >
            <WifiOff className="h-3 w-3" />
            {connectionState.replace("_", " ")}
          </span>
        )}
        {needsResync && (
          <button
            type="button"
            onClick={onResync}
            className="inline-flex items-center gap-1 rounded border border-amber-500/40 bg-amber-500/15 px-1.5 py-0.5 text-[10px] text-amber-200 hover:bg-amber-500/25"
          >
            <RefreshCw className="h-2.5 w-2.5" />
            Resync
          </button>
        )}
      </div>
    </div>
  );
}
