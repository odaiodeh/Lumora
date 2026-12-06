import { useEffect, useRef, useState } from "react";
import {
  GRAPH_COORDINATOR_KEY,
  type AdmissionRecord,
  type BudgetScopeSnapshot,
  type ExecutionApproval,
  type GraphDraft,
  type StoredRevision,
} from "../../contracts";
import { parseGraphConfigStrict } from "../../domain";
import type { ExecutionStreamSnapshot } from "../../ports";
import { useControlPlane } from "../shared/ControlPlaneContext";

export interface LiveChildTarget {
  inlineGraph?: GraphDraft;
  pinnedProgramRef?: { programId: string; revision: number };
}

export interface LiveExecutionState {
  admission: AdmissionRecord | null;
  pinnedRevision: StoredRevision | null;
  liveGraph: GraphDraft | null;
  loadError: string | null;
  budgetError: string | null;
  streamSnapshot: ExecutionStreamSnapshot | null;
  budgetScopes: BudgetScopeSnapshot[];
  approvals: ExecutionApproval[];
  resync: () => Promise<void>;
  refreshApprovals: () => Promise<void>;
}

export function useLiveExecution(
  executionId: string | null,
  enabled: boolean,
  childTarget?: LiveChildTarget,
): LiveExecutionState {
  const { client, stream } = useControlPlane();
  const [admission, setAdmission] = useState<AdmissionRecord | null>(null);
  const [pinnedRevision, setPinnedRevision] = useState<StoredRevision | null>(null);
  const [liveGraph, setLiveGraph] = useState<GraphDraft | null>(null);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [budgetError, setBudgetError] = useState<string | null>(null);
  const [streamSnapshot, setStreamSnapshot] = useState<ExecutionStreamSnapshot | null>(null);
  const [budgetScopes, setBudgetScopes] = useState<BudgetScopeSnapshot[]>([]);
  const [approvals, setApprovals] = useState<ExecutionApproval[]>([]);
  const [resyncFn, setResyncFn] = useState<(() => Promise<void>) | null>(null);
  const loadedRevKey = useRef<string | null>(null);

  const inlineGraph = childTarget?.inlineGraph;
  const pinnedProgId = childTarget?.pinnedProgramRef?.programId ?? null;
  const pinnedProgRev = childTarget?.pinnedProgramRef?.revision ?? null;

  useEffect(() => {
    if (!enabled || !executionId) {
      setStreamSnapshot(null);
      setResyncFn(null);
      setLoadError(null);
      setBudgetError(null);
      return;
    }
    let active = true;
    loadedRevKey.current = null;
    setAdmission(null);
    setPinnedRevision(null);
    setLiveGraph(inlineGraph ?? null);
    setLoadError(null);
    setBudgetError(null);
    setBudgetScopes([]);
    setApprovals([]);

    const handle = stream.subscribe(
      executionId,
      (snap) => {
        if (active) setStreamSnapshot(snap);
      },
      { pollIntervalMs: 1000 },
    );
    setResyncFn(() => () => handle.resync());

    const refreshMeta = async (): Promise<void> => {
      try {
        let rec: AdmissionRecord;
        try {
          rec = await client.getAdmission(executionId);
        } catch (primaryErr) {
          const colonIdx = executionId.indexOf(":");
          if (colonIdx > 0) {
            rec = await client.getAdmission(executionId.slice(0, colonIdx));
          } else {
            throw primaryErr;
          }
        }
        if (!active) return;
        setAdmission(rec);
        setLoadError(null);

        if (inlineGraph) {
          setLiveGraph(inlineGraph);
        } else {
          const targetProgId = pinnedProgId ?? rec.program_id;
          const targetProgRev = pinnedProgRev ?? rec.program_revision;
          const revKey = `${targetProgId}@${targetProgRev}`;
          if (loadedRevKey.current !== revKey) {
            loadedRevKey.current = revKey;
            try {
              const rev = await client.getRevision(targetProgId, targetProgRev);
              if (!active) return;
              setPinnedRevision(rev);
              if (rev.coordinator_key === GRAPH_COORDINATOR_KEY) {
                const parsed = parseGraphConfigStrict(rev.config);
                setLiveGraph(parsed.ok ? parsed.graph : null);
              } else {
                setLiveGraph(null);
              }
            } catch (revErr) {
              if (active) {
                setPinnedRevision(null);
                setLiveGraph(null);
                setLoadError(
                  revErr instanceof Error ? revErr.message : "Unable to load pinned revision graph",
                );
              }
            }
          }
        }

        const [scopesResult, aprs] = await Promise.all([
          client
            .listBudgetScopes(rec.root_execution_id)
            .then((items) => ({ ok: true as const, items }))
            .catch((err) => ({
              ok: false as const,
              error: err instanceof Error ? err.message : "Unable to read budget scopes",
            })),
          client.listExecutionApprovals(executionId, false).catch(() => []),
        ]);
        if (active) {
          if (scopesResult.ok) {
            setBudgetScopes(scopesResult.items);
            setBudgetError(null);
          } else {
            setBudgetError(scopesResult.error);
          }
          setApprovals(aprs);
        }
      } catch (err) {
        if (active) {
          setAdmission(null);
          setLoadError(err instanceof Error ? err.message : "Unable to observe execution");
        }
      }
    };
    void refreshMeta();
    const timer = setInterval(() => void refreshMeta(), 1200);
    return () => {
      active = false;
      clearInterval(timer);
      handle.stop();
    };
  }, [client, stream, enabled, executionId, inlineGraph, pinnedProgId, pinnedProgRev]);

  return {
    admission,
    pinnedRevision,
    liveGraph,
    loadError,
    budgetError,
    streamSnapshot,
    budgetScopes,
    approvals,
    resync: async () => {
      if (resyncFn) await resyncFn();
    },
    refreshApprovals: async () => {
      if (!executionId) return;
      const items = await client.listExecutionApprovals(executionId, false).catch(() => []);
      setApprovals(items);
    },
  };
}
