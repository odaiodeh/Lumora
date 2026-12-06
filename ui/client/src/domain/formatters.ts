import type { DriftReport, StepOccurrence } from "../contracts";

export interface ParsedOccurrenceKey {
  stepUid: string;
  visit: number;
}

const MAX_SAFE_BIGINT = BigInt(Number.MAX_SAFE_INTEGER);

/** Parse a non-negative integer decimal string losslessly within JS safe-integer bounds. */
export function parseExactNonNegSafeInt(
  raw: string,
  label: string,
): { ok: true; value: number | null } | { ok: false; error: string } {
  const trimmed = raw.trim();
  if (!trimmed) return { ok: true, value: null };
  if (!/^\d+$/.test(trimmed)) {
    return { ok: false, error: `${label} must be a non-negative integer` };
  }
  const parsed = BigInt(trimmed);
  if (parsed > MAX_SAFE_BIGINT) {
    return {
      ok: false,
      error: `${label} exceeds exact safe integer limit (${Number.MAX_SAFE_INTEGER})`,
    };
  }
  return { ok: true, value: Number(parsed) };
}

/** Format exact integer micro-USD (1 USD = 1_000_000 micro-USD) without float rounding drift. */
export function formatMicroUsd(microUsd: number): string {
  const safe = Math.trunc(microUsd);
  const negative = safe < 0;
  const abs = Math.abs(safe);
  const dollars = Math.floor(abs / 1_000_000);
  const rem = abs % 1_000_000;
  if (abs > 0 && rem % 100 !== 0) {
    const sixDecimals = rem.toString().padStart(6, "0");
    return `${negative ? "-" : ""}$${dollars}.${sixDecimals}`;
  }
  const fourDecimals = Math.floor(rem / 100)
    .toString()
    .padStart(4, "0");
  return `${negative ? "-" : ""}$${dollars}.${fourDecimals}`;
}

export function formatTokens(tokens: number): string {
  const safe = Math.max(0, Math.trunc(tokens));
  if (safe >= 1_000_000) return `${(safe / 1_000_000).toFixed(2)}M`;
  if (safe >= 1_000) return `${(safe / 1_000).toFixed(1)}k`;
  return String(safe);
}

export function formatDeadlineCountdown(
  deadlineEpochMs: number | null | undefined,
  nowEpochMs: number = Date.now(),
): string {
  if (deadlineEpochMs === null || deadlineEpochMs === undefined) return "No deadline";
  const remainingMs = deadlineEpochMs - nowEpochMs;
  if (remainingMs <= 0) return "Expired";
  const totalSeconds = Math.ceil(remainingMs / 1000);
  const hours = Math.floor(totalSeconds / 3600);
  const minutes = Math.floor((totalSeconds % 3600) / 60);
  const seconds = totalSeconds % 60;
  if (hours > 0) return `${hours}h ${minutes}m`;
  if (minutes > 0) return `${minutes}m ${seconds}s`;
  return `${seconds}s`;
}

export function parseOccurrenceKey(occurrenceKey: string): ParsedOccurrenceKey {
  const hashIdx = occurrenceKey.lastIndexOf("#");
  if (hashIdx <= 0) {
    return { stepUid: occurrenceKey, visit: 1 };
  }
  const stepUid = occurrenceKey.slice(0, hashIdx);
  const visitNum = Number.parseInt(occurrenceKey.slice(hashIdx + 1), 10);
  return {
    stepUid,
    visit: Number.isFinite(visitNum) && visitNum >= 1 ? visitNum : 1,
  };
}

export function groupOccurrencesByStep(
  occurrences: readonly StepOccurrence[],
): Map<string, StepOccurrence[]> {
  const grouped = new Map<string, StepOccurrence[]>();
  for (const item of occurrences) {
    const { stepUid } = parseOccurrenceKey(item.occurrence_key);
    const list = grouped.get(stepUid);
    if (list) {
      list.push(item);
    } else {
      grouped.set(stepUid, [item]);
    }
  }
  return grouped;
}

export function formatLatencyMs(latencyMs: number | null | undefined): string {
  if (latencyMs === null || latencyMs === undefined) return "—";
  if (latencyMs >= 1000) return `${(latencyMs / 1000).toFixed(2)}s`;
  return `${latencyMs}ms`;
}

export function summarizeDrift(report: DriftReport | null): {
  label: string;
  severity: "none" | "advisory" | "breaking";
  count: number;
} {
  if (!report || !report.has_drift) {
    return { label: "In sync", severity: "none", count: 0 };
  }
  const count = report.items.length;
  if (report.has_breaking_drift) {
    return {
      label: `${count} breaking drift${count === 1 ? "" : "s"}`,
      severity: "breaking",
      count,
    };
  }
  return {
    label: `${count} advisory update${count === 1 ? "" : "s"}`,
    severity: "advisory",
    count,
  };
}

export function formatTimestamp(value: string | number): string {
  const date = typeof value === "number" ? new Date(value) : new Date(value);
  if (Number.isNaN(date.getTime())) return String(value);
  return date.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", second: "2-digit" });
}
