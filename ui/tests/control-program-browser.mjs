/** UI-owned inline control acceptance; caller owns page and API fixture lifetimes. */
import assert from 'node:assert/strict';

export async function verifyInlineControl(page, loginURL, kind) {
  assert.ok(['map', 'repeat', 'choose', 'wait'].includes(kind));
  const errors = [];
  page.on('pageerror', error => errors.push(error.message));
  await page.goto(loginURL);
  await page.getByRole('button', { name: 'Accept', exact: true }).click();
  await page.getByRole('button', { name: 'Create program', exact: true }).click();
  const name = `Inline ${kind} ${Date.now()}`;
  await page.getByLabel('Program name', { exact: true }).fill(name);
  await page.getByLabel('Program source', { exact: true }).selectOption('["graph","1"]');
  await page.getByLabel('Create inline Program', { exact: true }).selectOption(JSON.stringify([kind, '1']));
  await page.getByRole('button', { name: 'Create inline body', exact: true }).click();
  const input = kind === 'map' ? { items: ['first', 'second'] } : kind === 'repeat' ? { state: { name: 'repeat' } } : kind === 'choose' ? { choice: 'yes', name: 'chosen' } : {};
  await page.getByLabel('Block input projection', { exact: true }).fill(JSON.stringify({ kind: 'literal', value: input }));
  const outer = await page.getByLabel('Start block', { exact: true }).inputValue();
  await page.getByRole('button', { name: 'Edit inline body', exact: true }).click();
  if (kind === 'map') {
    await page.getByLabel('Concurrency', { exact: true }).fill('2');
    await page.getByLabel('Max Items', { exact: true }).fill('2');
  } else if (kind === 'repeat') await page.getByLabel('Max Iterations', { exact: true }).fill('2');
  else if (kind === 'choose') await page.getByLabel('Branches', { exact: true }).fill(JSON.stringify({ yes: 'body' }));
  else {
    await page.getByLabel('Channel', { exact: true }).fill('browser-event');
    await page.getByLabel('Timeout Seconds', { exact: true }).fill('0.1');
  }
  if (kind !== 'wait') {
    const binding = page.getByRole('group', { name: 'body', exact: true });
    await binding.getByLabel('Create inline Program', { exact: true }).selectOption('["graph","1"]');
    await binding.getByRole('button', { name: 'Create inline body', exact: true }).click();
    await binding.getByRole('button', { name: 'Edit inline body', exact: true }).click();
    await page.getByLabel('Reusable program', { exact: true }).selectOption('browser-map-body');
    await page.getByLabel('Reusable program revision', { exact: true }).selectOption('1');
    await page.getByRole('button', { name: 'Add program block', exact: true }).click();
    await page.getByLabel('Block input projection', { exact: true }).fill(JSON.stringify({ name: { kind: 'path', path: kind === 'map' ? ['input', 'item'] : kind === 'repeat' ? ['input', 'state', 'name'] : ['input', 'name'] } }));
    const inner = await page.getByLabel('Start block', { exact: true }).inputValue();
    await page.getByText('Program data mappings', { exact: true }).click();
    await page.getByLabel('Program output projection', { exact: true }).fill(JSON.stringify(kind !== 'repeat'
      ? { kind: 'path', path: ['results', inner] }
      : { state: { kind: 'path', path: ['input', 'state'] }, done: { kind: 'literal', value: false } }));
  }
  await page.getByRole('navigation', { name: 'Program body' }).getByRole('button', { name, exact: true }).click();
  await page.getByText('Program data mappings', { exact: true }).click();
  await page.getByLabel('Program output projection', { exact: true }).fill(JSON.stringify({ kind: 'path', path: ['results', outer] }));
  const publishing = page.waitForResponse(response => response.request().method() === 'POST' && response.url().endsWith('/revisions'));
  await page.getByRole('button', { name: 'Publish program', exact: true }).click();
  const publication = await publishing;
  assert.equal(publication.status(), 201, await publication.text());
  const revision = await publication.json();
  assert.equal(revision.definition.implementation.steps[0].program.implementation.implementation, kind);
  await page.getByRole('button', { name: 'Run program', exact: true }).click();
  await page.waitForURL('**/executions/*');
  const root = page.url();
  await page.getByRole('region', { name: 'Executed graph', exact: true }).waitFor();
  const result = page.getByRole('region', { name: 'Execution result', exact: true });
  await result.waitFor();
  const rendered = await result.innerText();
  if (kind === 'map') { assert.match(rendered, /typed:middle:first/); assert.match(rendered, /typed:middle:second/); }
  else if (kind === 'repeat') { assert.match(rendered, /limit_reached/); assert.match(rendered, /"iterations": 2/); }
  else if (kind === 'choose') { assert.match(rendered, /typed:middle:chosen/); assert.match(rendered, /"branch": "yes"/); }
  else assert.match(rendered, /timed_out/);
  await page.getByRole('region', { name: 'Observed calls', exact: true }).getByRole('link', { name: 'Inspect child', exact: true }).click();
  const rows = page.getByRole('region', { name: 'Observed calls', exact: true }).getByRole('row').filter({ hasText: 'body' });
  await page.getByRole('region', { name: 'Execution result', exact: true }).waitFor();
  const expected = kind === 'wait' ? 0 : kind === 'choose' ? 1 : 2;
  if (expected) await rows.first().waitFor();
  else await page.getByRole('region', { name: 'Observed calls', exact: true }).getByRole('row').filter({ hasText: 'message_wait' }).waitFor();
  assert.equal(await rows.count(), expected);
  if (kind === 'map' || kind === 'repeat') {
    const prefix = kind === 'map' ? 'item' : 'iteration';
    await rows.getByRole('cell', { name: `${prefix}-0`, exact: true }).waitFor();
    await rows.getByRole('cell', { name: `${prefix}-1`, exact: true }).waitFor();
  }
  if (kind === 'wait') await page.getByRole('region', { name: 'Observed calls', exact: true }).getByRole('cell', { name: 'timed_out', exact: true }).waitFor();
  const links = rows.getByRole('link', { name: 'Inspect child', exact: true });
  const children = await links.evaluateAll(items => items.map(item => item.getAttribute('href')));
  assert.equal(new Set(children).size, expected);
  assert.deepEqual(errors, []);
  return { kind, program: revision.definition.program_id, root, children };
}
