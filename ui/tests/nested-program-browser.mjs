/** Real production App journey against support.program_browser's signed-session fixture.
 * The caller owns the Playwright page, browser lifetime and fixture cleanup.
 */
import assert from 'node:assert/strict';

export async function verifyNestedProgram(page, loginURL, screenshot) {
  const failures = [];
  page.on('pageerror', error => failures.push(error.message));
  await page.goto(loginURL);
  await page.getByRole('button', { name: 'Accept', exact: true }).click();
  await page.getByRole('button', { name: 'Create program', exact: true }).click();
  const name = `Nested browser proof ${Date.now()}`;
  await page.getByLabel('Program name', { exact: true }).fill(name);
  await page.getByLabel('Program source', { exact: true }).selectOption('["graph","1"]');
  await page.getByLabel('Create inline Program', { exact: true }).selectOption('["graph","1"]');
  await page.getByRole('button', { name: 'Create inline body', exact: true }).click();
  await page.getByRole('button', { name: 'Edit inline body', exact: true }).click();
  await page.getByLabel('Reusable program', { exact: true }).selectOption('browser-map-body');
  await page.getByLabel('Reusable program revision', { exact: true }).selectOption('1');
  await page.getByRole('button', { name: 'Add program block', exact: true }).click();
  await page.getByLabel('Block input projection', { exact: true }).fill(JSON.stringify({ name: { kind: 'literal', value: 'nested-proof' } }));
  const inner = await page.getByLabel('Start block', { exact: true }).inputValue();
  await page.getByText('Program data mappings', { exact: true }).click();
  await page.getByLabel('Program output projection', { exact: true }).fill(JSON.stringify({ kind: 'path', path: ['results', inner] }));
  await page.getByRole('navigation', { name: 'Program body' }).getByRole('button', { name, exact: true }).click();
  const outer = await page.getByLabel('Start block', { exact: true }).inputValue();
  await page.getByText('Program data mappings', { exact: true }).click();
  await page.getByLabel('Program output projection', { exact: true }).fill(JSON.stringify({ kind: 'path', path: ['results', outer] }));
  const saving = page.waitForResponse(response => response.request().method() === 'PUT' && response.url().includes('/api/programs/'));
  await page.getByRole('button', { name: 'Save draft', exact: true }).click();
  const response = await saving;
  assert.equal(response.status(), 200);
  const saved = await response.json();
  assert.equal(saved.definition.implementation.steps[0].program.implementation.steps[0].program.revision, 1);
  const publishing = page.waitForResponse(response => response.request().method() === 'POST' && response.url().endsWith('/revisions'));
  await page.getByRole('button', { name: 'Publish program', exact: true }).click();
  const publication = await publishing;
  assert.equal(publication.status(), 201, await publication.text());
  await page.reload();
  await page.getByRole('button', { name: new RegExp(`${name}.*Draft version 1`) }).click();
  await page.locator('.react-flow__node').filter({ hasText: 'Inline workflow' }).click();
  await page.getByRole('button', { name: 'Edit inline body', exact: true }).click();
  assert.equal(await page.getByLabel('Start block', { exact: true }).inputValue(), inner);
  await page.getByRole('navigation', { name: 'Program body' }).getByRole('button', { name, exact: true }).click();
  await page.getByRole('button', { name: 'Run program', exact: true }).click();
  await page.waitForURL('**/executions/*');
  const rootURL = page.url();
  const rootResult = page.getByRole('region', { name: 'Execution result', exact: true });
  await rootResult.waitFor();
  assert.match(await rootResult.innerText(), /nested-proof/);
  await page.getByRole('region', { name: 'Executed graph', exact: true }).waitFor();
  const executions = [rootURL];
  for (let depth = 0; depth < 2; depth++) {
    await page.getByRole('region', { name: 'Observed calls', exact: true }).getByRole('link', { name: 'Inspect child', exact: true }).click();
    await page.getByRole('region', { name: 'Execution result', exact: true }).waitFor();
    await page.getByRole('region', { name: 'Executed graph', exact: true }).waitFor();
    executions.push(page.url());
  }
  await page.getByRole('region', { name: 'Observed calls', exact: true }).getByRole('row').filter({ hasText: 'typed-work' }).waitFor();
  assert.equal(new Set(executions).size, 3);
  assert.deepEqual(failures, []);
  if (screenshot) await page.screenshot({ path: screenshot, fullPage: true });
  return { program: saved.definition.program_id, revision: 1, executions };
}
