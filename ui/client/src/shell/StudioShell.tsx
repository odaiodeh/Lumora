import { useCallback, useEffect, useState } from "react";
import { RefreshCw } from "lucide-react";
import { ControlPlaneApiError } from "../adapters";
import type {
  AdmissionSummary,
  CallableDescriptor,
  ConnectionView,
  DriftReport,
  ExecutionApproval,
  OAuthAppView,
  OperationDescriptor,
  ProgramDraft,
  ResourceDescriptor,
  ResourceView,
  ReviewRecord,
  SubscriptionView,
} from "../contracts";
import { InboxView } from "../features/inbox/InboxView";
import { LibraryView, type LibraryTabKey } from "../features/library/LibraryView";
import { CommandPalette, type SurfaceKey } from "../features/palette/CommandPalette";
import { useControlPlane } from "../features/shared/ControlPlaneContext";
import type { StudioMode } from "../features/studio/StudioToolbar";
import { StudioView } from "../features/studio/StudioView";
import { TriggersView } from "../features/triggers/TriggersView";
import type { ControlPlanePort } from "../ports";
import { ActivityRail } from "./ActivityRail";
import { AuthGate } from "./AuthGate";

type AuthState = "loading" | "authenticated" | "unauthenticated";

function isUnauthorized(err: unknown): boolean {
  return err instanceof ControlPlaneApiError && err.status === 401;
}

function isServiceMissing(err: unknown): boolean {
  return err instanceof ControlPlaneApiError && err.status === 503;
}

async function fetchAllReviews(client: ControlPlanePort): Promise<ReviewRecord[]> {
  const collected: ReviewRecord[] = [];
  const seenCursors = new Set<string>();
  let cursor = "";
  while (true) {
    const res = await client.listReviewInbox(cursor, 100);
    collected.push(...res.reviews);
    if (!res.next_cursor || seenCursors.has(res.next_cursor)) break;
    seenCursors.add(res.next_cursor);
    cursor = res.next_cursor;
  }
  return collected;
}

async function fetchAllAdmissions(client: ControlPlanePort): Promise<AdmissionSummary[]> {
  const collected: AdmissionSummary[] = [];
  const pageSize = 200;
  let offset = 0;
  while (true) {
    const batch = await client.listAdmissions({ limit: pageSize, offset });
    collected.push(...batch);
    if (batch.length < pageSize) break;
    offset += batch.length;
  }
  return collected;
}

export function StudioShell() {
  const { client } = useControlPlane();
  const [authState, setAuthState] = useState<AuthState>("loading");
  const [authDetail, setAuthDetail] = useState<string | null>(null);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [reviewsUnavailable, setReviewsUnavailable] = useState<string | null>(null);
  const [surface, setSurface] = useState<SurfaceKey>("studio");
  const [libraryTab, setLibraryTab] = useState<LibraryTabKey>("programs");
  const [studioMode, setStudioMode] = useState<StudioMode>("design");
  const [paletteOpen, setPaletteOpen] = useState(false);
  const [dark, setDark] = useState(true);

  const [callables, setCallables] = useState<CallableDescriptor[]>([]);
  const [operations, setOperations] = useState<OperationDescriptor[]>([]);
  const [resourceTypes, setResourceTypes] = useState<ResourceDescriptor[]>([]);
  const [resources, setResources] = useState<ResourceView[]>([]);
  const [programs, setPrograms] = useState<ProgramDraft[]>([]);
  const [oauthApps, setOAuthApps] = useState<OAuthAppView[]>([]);
  const [connections, setConnections] = useState<ConnectionView[]>([]);
  const [admissions, setAdmissions] = useState<AdmissionSummary[]>([]);
  const [approvals, setApprovals] = useState<ExecutionApproval[]>([]);
  const [reviews, setReviews] = useState<ReviewRecord[]>([]);
  const [subscriptions, setSubscriptions] = useState<SubscriptionView[]>([]);
  const [driftByProgram, setDriftByProgram] = useState<Record<string, DriftReport>>({});

  const [selectedProgramId, setSelectedProgramId] = useState<string | null>(null);
  const [selectedExecutionId, setSelectedExecutionId] = useState<string | null>(null);

  useEffect(() => {
    document.documentElement.classList.toggle("dark", dark);
  }, [dark]);

  useEffect(() => {
    const onKeyDown = (e: KeyboardEvent): void => {
      if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === "k") {
        e.preventDefault();
        setPaletteOpen((v) => !v);
      } else if (e.key === "Escape") {
        setPaletteOpen(false);
      }
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, []);

  const refreshAll = useCallback(async (): Promise<void> => {
    const errors: string[] = [];
    let unauth: string | null = null;
    let revUnavail: string | null = null;
    const read = async <T,>(
      label: string,
      fn: () => Promise<T>,
      fallback: T,
      allowServiceMissing = false,
    ): Promise<T> => {
      try {
        return await fn();
      } catch (err) {
        if (isUnauthorized(err)) {
          unauth = err instanceof ControlPlaneApiError ? err.detail : "Authentication required";
        } else if (label === "reviews" && isServiceMissing(err)) {
          revUnavail = err instanceof ControlPlaneApiError ? err.detail : "Service unavailable";
        } else if (!(allowServiceMissing && isServiceMissing(err))) {
          errors.push(`${label}: ${err instanceof Error ? err.message : String(err)}`);
        }
        return fallback;
      }
    };

    const [
      nextCallables,
      nextOps,
      nextResTypes,
      nextResPage,
      nextPrograms,
      nextOAuthApps,
      nextConns,
      nextAdmissions,
      nextReviews,
      nextSubs,
    ] = await Promise.all([
      read("callables", () => client.listCallables(), []),
      read("operations", () => client.listOperations(), []),
      read("resource types", () => client.listResourceTypes(), []),
      read("resources", () => client.listResources({ limit: 200 }), {
        resources: [],
        total: 0,
        offset: 0,
        limit: 200,
      }),
      read("programs", () => client.listPrograms(), []),
      read("OAuth apps", () => client.listOAuthApps(), [], true),
      read("connections", () => client.listConnections(), [], true),
      read("admissions", () => fetchAllAdmissions(client), []),
      read("reviews", () => fetchAllReviews(client), []),
      read("subscriptions", () => client.listSubscriptions(), [], true),
    ]);

    if (unauth !== null) {
      setAuthState("unauthenticated");
      setAuthDetail(unauth);
      return;
    }

    setAuthState("authenticated");
    setAuthDetail(null);
    setReviewsUnavailable(revUnavail);
    setLoadError(errors.length > 0 ? errors.join(" · ") : null);

    setCallables(nextCallables);
    setOperations(nextOps);
    setResourceTypes(nextResTypes);
    setResources(nextResPage.resources);
    setPrograms(nextPrograms);
    setOAuthApps(nextOAuthApps);
    setConnections(nextConns);
    setAdmissions(nextAdmissions);
    setReviews(nextReviews);
    setSubscriptions(nextSubs);

    setSelectedProgramId((prev) =>
      prev && nextPrograms.some((p) => p.program_id === prev)
        ? prev
        : nextPrograms[0]?.program_id ?? null,
    );
    setSelectedExecutionId((prev) =>
      prev && nextAdmissions.some((a) => a.admission.execution_id === prev)
        ? prev
        : nextAdmissions[0]?.admission.execution_id ?? null,
    );

    const approvalBatches = await Promise.all(
      nextAdmissions.map((a) =>
        client.listExecutionApprovals(a.admission.execution_id, true).catch(() => []),
      ),
    );
    setApprovals(approvalBatches.flat());

    const driftEntries = await Promise.all(
      nextPrograms
        .filter((p) => p.latest_revision !== null && p.latest_revision !== undefined)
        .map(async (p) => {
          const rep = await client.getDrift(p.program_id, p.latest_revision!).catch(() => null);
          return rep ? ([p.program_id, rep] as const) : null;
        }),
    );
    const driftMap: Record<string, DriftReport> = {};
    for (const entry of driftEntries) {
      if (entry) driftMap[entry[0]] = entry[1];
    }
    setDriftByProgram(driftMap);
  }, [client]);

  useEffect(() => {
    void refreshAll();
  }, [refreshAll]);

  if (authState === "unauthenticated") {
    return <AuthGate detail={authDetail} onRetry={() => void refreshAll()} />;
  }

  const pendingInboxCount =
    approvals.filter((a) => a.status === "pending").length +
    reviews.filter((r) => r.status === "pending").length +
    connections.filter((c) => c.status === "needs_reauth").length +
    Object.values(driftByProgram).filter((d) => d.has_drift).length;

  return (
    <div className="flex h-screen w-screen overflow-hidden bg-background text-foreground">
      <ActivityRail
        activeSurface={surface}
        inboxCount={pendingInboxCount}
        dark={dark}
        onSelectSurface={setSurface}
        onOpenPalette={() => setPaletteOpen(true)}
        onToggleTheme={() => setDark((d) => !d)}
      />

      <main className="flex flex-1 flex-col overflow-hidden">
        {loadError && (
          <div
            role="alert"
            data-testid="shell-load-error"
            className="flex items-center justify-between gap-2 border-b border-rose-500/40 bg-rose-500/10 px-3 py-1.5 font-mono text-[11px] text-rose-300"
          >
            <span className="truncate">Control Plane read error: {loadError}</span>
            <button
              type="button"
              onClick={() => void refreshAll()}
              className="inline-flex shrink-0 items-center gap-1 rounded border border-rose-500/40 px-2 py-0.5 hover:bg-rose-500/20"
            >
              <RefreshCw className="h-3 w-3" />
              Retry
            </button>
          </div>
        )}

        <div className="flex-1 overflow-hidden">
          {surface === "studio" && (
            <StudioView
              programs={programs}
              callables={callables}
              admissions={admissions}
              selectedProgramId={selectedProgramId}
              selectedExecutionId={selectedExecutionId}
              mode={studioMode}
              onSelectProgram={setSelectedProgramId}
              onSelectExecution={setSelectedExecutionId}
              onModeChange={setStudioMode}
              onRefreshAll={refreshAll}
            />
          )}

          {surface === "inbox" && (
            <InboxView
              approvals={approvals}
              reviews={reviews}
              reviewsUnavailable={reviewsUnavailable}
              connections={connections}
              programs={programs}
              driftByProgram={driftByProgram}
              onJumpToConnections={() => {
                setSurface("library");
                setLibraryTab("connections");
              }}
              onJumpToProgram={(programId) => {
                setSelectedProgramId(programId);
                setStudioMode("design");
                setSurface("studio");
              }}
              onRefreshAll={refreshAll}
            />
          )}

          {surface === "library" && (
            <LibraryView
              activeTab={libraryTab}
              onTabChange={setLibraryTab}
              programs={programs}
              callables={callables}
              operations={operations}
              resourceTypes={resourceTypes}
              resources={resources}
              oauthApps={oauthApps}
              connections={connections}
              onOpenInStudio={(programId) => {
                setSelectedProgramId(programId);
                setStudioMode("design");
                setSurface("studio");
              }}
              onLaunchedExecution={(programId, executionId) => {
                setSelectedProgramId(programId);
                setSelectedExecutionId(executionId);
                setStudioMode("live");
                setSurface("studio");
              }}
              onRefreshAll={refreshAll}
            />
          )}

          {surface === "triggers" && (
            <TriggersView
              programs={programs}
              subscriptions={subscriptions}
              onRefreshAll={refreshAll}
              onOpenExecution={(programId, executionId) => {
                setSelectedProgramId(programId);
                setSelectedExecutionId(executionId);
                setStudioMode("live");
                setSurface("studio");
              }}
            />
          )}
        </div>
      </main>

      <CommandPalette
        open={paletteOpen}
        onClose={() => setPaletteOpen(false)}
        programs={programs}
        admissions={admissions}
        onNavigateSurface={setSurface}
        onSelectLibraryTab={setLibraryTab}
        onOpenProgram={(programId, mode) => {
          setSelectedProgramId(programId);
          setStudioMode(mode ?? "design");
          setSurface("studio");
        }}
        onOpenExecution={(programId, executionId) => {
          setSelectedProgramId(programId);
          setSelectedExecutionId(executionId);
          setStudioMode("live");
          setSurface("studio");
        }}
      />
    </div>
  );
}
