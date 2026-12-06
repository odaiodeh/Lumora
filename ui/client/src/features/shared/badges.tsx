import type {
  ConnectionStatus,
  Effects,
  ExecutionRunStatus,
  Mediation,
  StepOccurrenceStatus,
  TrustTier,
} from "../../contracts";
import type { StepVisualKind } from "../../domain";

const BASE =
  "inline-flex items-center gap-1 rounded px-1.5 py-0.5 font-mono text-[10px] font-medium uppercase tracking-wider border";

export function StepKindBadge({ kind }: { kind: StepVisualKind }) {
  const cls =
    kind === "OP"
      ? "border-sky-500/30 bg-sky-500/10 text-sky-400"
      : kind === "PROGRAM"
        ? "border-violet-500/30 bg-violet-500/10 text-violet-300"
        : "border-amber-500/30 bg-amber-500/10 text-amber-300";
  return <span className={`${BASE} ${cls}`}>{kind}</span>;
}

export function EffectsBadge({ effects }: { effects: Effects }) {
  const cls =
    effects === "pure"
      ? "border-emerald-500/30 bg-emerald-500/10 text-emerald-400"
      : effects === "idempotent"
        ? "border-sky-500/30 bg-sky-500/10 text-sky-300"
        : effects === "reconcilable"
          ? "border-amber-500/30 bg-amber-500/10 text-amber-300"
          : "border-rose-500/35 bg-rose-500/10 text-rose-400";
  return (
    <span className={`${BASE} ${cls}`} title={`Effects.${effects.toUpperCase()}`}>
      {effects}
    </span>
  );
}

export function MediationBadge({ mediation }: { mediation: Mediation }) {
  const cls =
    mediation === "full"
      ? "border-emerald-500/25 bg-emerald-500/10 text-emerald-300"
      : "border-zinc-500/30 bg-zinc-500/10 text-zinc-400";
  return (
    <span className={`${BASE} ${cls}`} title={`Mediation.${mediation.toUpperCase()}`}>
      {mediation}
    </span>
  );
}

export function TrustTierBadge({ tier }: { tier: TrustTier }) {
  const cls =
    tier === "trusted_code"
      ? "border-indigo-500/30 bg-indigo-500/10 text-indigo-300"
      : "border-orange-500/30 bg-orange-500/10 text-orange-300";
  return <span className={`${BASE} ${cls}`}>{tier === "trusted_code" ? "Tier-1" : "Tier-2"}</span>;
}

export function RunStatusBadge({ status }: { status: ExecutionRunStatus | StepOccurrenceStatus }) {
  const cls =
    status === "completed"
      ? "border-emerald-500/30 bg-emerald-500/10 text-emerald-400"
      : status === "running"
        ? "border-sky-500/40 bg-sky-500/15 text-sky-300"
        : status === "failed"
          ? "border-rose-500/40 bg-rose-500/15 text-rose-400"
          : status === "cancelled"
            ? "border-zinc-500/30 bg-zinc-500/10 text-zinc-400"
            : "border-violet-500/30 bg-violet-500/10 text-violet-300";
  return (
    <span className={`${BASE} ${cls}`} role="status" aria-label={`Status ${status}`}>
      {status}
    </span>
  );
}

export function ConnectionStatusBadge({ status }: { status: ConnectionStatus }) {
  const label = status === "active" ? "CONNECTED" : status === "needs_reauth" ? "NEEDS_REAUTH" : "REVOKED";
  const cls =
    status === "active"
      ? "border-emerald-500/30 bg-emerald-500/10 text-emerald-400"
      : status === "needs_reauth"
        ? "border-amber-500/40 bg-amber-500/15 text-amber-300"
        : "border-rose-500/35 bg-rose-500/10 text-rose-400";
  return (
    <span className={`${BASE} ${cls}`} role="status" aria-label={`Connection ${label}`}>
      {label}
    </span>
  );
}
