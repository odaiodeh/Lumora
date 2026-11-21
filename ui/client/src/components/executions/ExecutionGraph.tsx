import React from 'react';
import { Link } from 'wouter';
import { useQuery } from '@tanstack/react-query';
import ReactFlow, { Background, Controls, MarkerType, type Edge, type Node } from 'react-flow-renderer';
import { getProgramRevision, type CallOccurrence, type ProgramExecution } from '@/api/programs';
import { executedBody, latestGraphCalls } from './graph-observation';
import { branchEdgeId, orderingEdgeId } from '@/features/programs/graph-authoring';

const colors = { running: '#d69e2e', completed: '#38a169', failed: '#e56a6a', cancelled: '#a0aec0', timed_out: '#d69e2e' };

/** Read-only definition plus observed calls; execution policy stays server-owned. */
export default function ExecutionGraph({ execution, calls, scope, teamId }: {
  execution: ProgramExecution; calls: CallOccurrence[]; scope: string; teamId?: string;
}) {
  const query = useQuery({
    queryKey: ['execution-definition', scope, execution.program.program_id, execution.program.revision],
    queryFn: ({ signal }) => getProgramRevision(execution.program, teamId, signal), retry: false,
  });
  if (query.isPending) return <p role="status">Loading executed definition…</p>;
  if (query.isError) return <p role="alert">Executed definition is unavailable. Calls remain inspectable below.</p>;
  let body;
  try { body = executedBody(execution, query.data); }
  catch { return <p role="alert">The published definition could not be matched to this execution.</p>; }
  if (body.implementation.kind !== 'graph') return <p className="text-sm text-muted-foreground">Custom coordinator: {body.implementation.implementation}. Its actual calls and waits appear below.</p>;
  const graph = body.implementation;
  const latest = latestGraphCalls(calls);
  const nodes: Node[] = graph.steps.map((step, index) => {
    const call = latest.get(step.uid);
    const name = String(step.metadata.display_name || step.uid);
    return { id: step.uid, position: { x: (index % 3) * 300, y: Math.floor(index / 3) * 150 },
      data: { label: <div className="space-y-1"><div className="font-medium">{name}</div><div className="text-xs">{call ? `${call.status} · step ${call.graph_step} / attempt ${call.attempt}` : 'No retained observation'}</div></div> },
      style: { width: 250, padding: 16, background: 'hsl(var(--card))', color: 'hsl(var(--foreground))', border: `2px solid ${call ? colors[call.status] : '#718096'}`, borderRadius: 10 },
    };
  });
  const edges: Edge[] = Object.entries(graph.edges).flatMap(([source, targets]) => targets.map(target => ({ id: orderingEdgeId(source, target), source, target, markerEnd: { type: MarkerType.ArrowClosed } })));
  for (const route of graph.conditions) for (const [label, target] of Object.entries(route.branches)) edges.push({ id: branchEdgeId(route.source, label, target), source: route.source, target, label, markerEnd: { type: MarkerType.ArrowClosed } });
  return <section aria-label="Executed graph" className="space-y-3">
    <h3 className="font-medium">Executed graph · revision {execution.program.revision}</h3>
    <p className="text-xs text-muted-foreground">Published topology with last retained call status. Edges show possible routes; unobserved blocks have no inferred status. Full calls and attempts appear below.</p>
    <div className="h-[380px] rounded-lg border bg-card"><ReactFlow key={JSON.stringify([execution.execution_id, execution.body_path])} nodes={nodes} edges={edges} nodesDraggable={false} nodesConnectable={false} elementsSelectable={false} deleteKeyCode={null} fitView><Background /><Controls showInteractive={false} /></ReactFlow></div>
    <details><summary className="cursor-pointer text-sm">Graph steps and latest observed calls</summary><ul className="mt-2 space-y-2">{graph.steps.map(step => {
      const call = latest.get(step.uid);
      return <li key={step.uid} className="rounded border p-3 text-sm"><span className="font-medium">{String(step.metadata.display_name || step.uid)}</span> · {call?.status ?? 'No retained observation'}
        {call?.child_execution_id && <Link className="ml-3 underline" href={`/executions/${encodeURIComponent(call.child_execution_id)}`}>Inspect latest child</Link>}
      </li>;
    })}</ul></details>
  </section>;
}
