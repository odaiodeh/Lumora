import type { CallOccurrence, ProgramBody, ProgramExecution, ProgramRevision } from '@/api/programs';
import { bodyAt } from '@/features/programs/owned-bodies';

/** Historical inspection resolves only the exact published revision and owned path. */
export function executedBody(execution: Pick<ProgramExecution, 'program' | 'body_path' | 'content_digest'>, revision: Pick<ProgramRevision, 'definition' | 'revision' | 'content_digest'>): ProgramBody {
  if (execution.program.program_id !== revision.definition.program_id || execution.program.revision !== revision.revision || execution.content_digest !== revision.content_digest) {
    throw new Error('Published definition does not match this execution');
  }
  return bodyAt(revision.definition, execution.body_path);
}

/** A UID can occur repeatedly. Choose the latest retained occurrence, never infer readiness. */
export function latestGraphCalls(calls: readonly CallOccurrence[]): Map<string, CallOccurrence> {
  const latest = new Map<string, CallOccurrence>();
  for (const call of calls) {
    if (call.graph_step === null || !['operation', 'element', 'program'].includes(call.kind)) continue;
    const previous = latest.get(call.call_site);
    if (!previous || previous.ordinal < call.ordinal) latest.set(call.call_site, call);
  }
  return latest;
}
