import assert from 'node:assert/strict';
import type { ProgramBody, ProgramDescriptor } from '../client/src/api/programs';
import { bodyAt, ownedBody, replaceBody, presentationAt, replacePresentation, retainPresentation } from '../client/src/features/programs/owned-bodies';
import { activeResourceSelections } from '../client/src/features/programs/resource-selections';

export function verifyOwnedBodyEditing() {
  const descriptor: ProgramDescriptor = { key: 'graph', version: '1', name: 'Graph', description: '', kind: 'graph', configuration_schema: {}, input_schema: null, output_schema: null };
  const graph = ownedBody(descriptor);
  const pinned = { program_id: 'review', revision: 3 };
  const root: ProgramBody = { ...graph, implementation: { kind: 'application', implementation: 'repeat', version: '1', config: {}, environments: {}, child_environment_imports: {}, children: { body: graph, reviewer: pinned } } };
  const original = structuredClone(root);
  const resource = { category: 'operations' as const, rid: 'coder' };
  assert.equal(graph.implementation.kind, 'graph');
  if (graph.implementation.kind !== 'graph') throw new Error('Expected graph');
  const changed: ProgramBody = { ...graph, execution_profile: 'sandbox', implementation: { ...graph.implementation, steps: [{ kind: 'operation', uid: 'code', element: resource, inputs: {}, outputs: {}, execution: {}, max_attempts: 1, metadata: {} }] } };
  const edited = replaceBody(root, ['body'], changed);
  assert.equal(bodyAt(edited, ['body']).execution_profile, 'sandbox');
  assert.deepEqual(root, original);
  assert.throws(() => bodyAt(root, ['reviewer']));
  assert.throws(() => replaceBody(root, ['reviewer'], graph));
  assert.throws(() => bodyAt(root, ['constructor']));
  assert.equal(edited.implementation.kind, 'application');
  if (edited.implementation.kind === 'application') assert.deepEqual(edited.implementation.children.reviewer, pinned);
  const selected = { source: { key: resource, revision: 'a'.repeat(64) }, adoption: 'reject' as const, body_path: ['body'] };
  assert.deepEqual(activeResourceSelections(edited.implementation, [selected]), [selected]);
  assert.deepEqual(activeResourceSelections(root.implementation, [selected]), []);
  const view = replacePresentation({ positions: { code: { x: 1, y: 2 } } }, ['body'], { positions: { code: { x: 3, y: 4 } } });
  assert.deepEqual(presentationAt(view, ['body']).positions.code, { x: 3, y: 4 });
  assert.deepEqual(view.positions.code, { x: 1, y: 2 });
  assert.deepEqual(retainPresentation(graph, view).children, {});
}
