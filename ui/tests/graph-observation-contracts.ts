import assert from 'node:assert/strict';
import type { CallOccurrence, ProgramBody, ProgramDefinition } from '../client/src/api/programs';
import { emptyGraphDefinition } from '../client/src/features/programs/authoring';
import { executedBody, latestGraphCalls } from '../client/src/components/executions/graph-observation';

export function verifyGraphObservation() {
  const body: ProgramBody = { implementation: emptyGraphDefinition(), input_schema: {}, output_schema: {}, execution_profile: null };
  const definition: ProgramDefinition = { ...body, program_id: 'root', name: 'Root', owner: { type: 'user', id: 'owner', display_name: 'Owner' }, implementation: { kind: 'application', implementation: 'repeat', version: '1', config: {}, environments: {}, child_environment_imports: {}, children: { body, pinned: { program_id: 'elsewhere', revision: 1 } } } };
  const revision = { definition, revision: 2, content_digest: 'exact-publication' };
  const execution = { program: { program_id: 'root', revision: 2 }, body_path: ['body'], content_digest: 'exact-publication' };
  assert.equal(executedBody(execution, revision), body);
  assert.throws(() => executedBody({ ...execution, content_digest: 'changed' }, revision));
  assert.throws(() => executedBody({ ...execution, program: { ...execution.program, revision: 3 } }, revision));
  assert.throws(() => executedBody({ ...execution, body_path: ['pinned'] }, revision));
  const first: CallOccurrence = { ordinal: 1, call_site: 'work', kind: 'operation', status: 'failed', graph_step: 0, attempt: 1, child_execution_id: null, call_key: null };
  const retry: CallOccurrence = { ...first, ordinal: 3, attempt: 2, status: 'completed' };
  const nextLoop: CallOccurrence = { ...first, ordinal: 5, graph_step: 1, status: 'running' };
  const timer: CallOccurrence = { ...first, ordinal: 7, kind: 'timer', status: 'completed', graph_step: null };
  const latest = latestGraphCalls([retry, timer, nextLoop, first]);
  assert.equal(latest.get('work'), nextLoop);
  assert.equal(latest.get('unvisited'), undefined);
  assert.equal(latestGraphCalls([timer]).size, 0);
}
