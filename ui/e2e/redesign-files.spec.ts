import { expect, test, type Page } from '@playwright/test';
import { journeyHost, moveTo, WS, type JourneyState, type Step } from './journey-fixtures';

/**  (Studio redesign slice 13, the gap  left open): the hints under Talk's composer send a CSV (to choose its internal columns),
 * a file to replace, and files the tick did not add to Advanced › Files, and Advanced › Files does those jobs with the Documents card.
 * The upload is the approval for each document: nothing is uploaded, handed to the designer or selected before the person's click, and
 * nothing at all while the designer is working. The host is answered at the network edge (journey-fixtures). */
const files = `/workspaces/${WS}/agent/advanced/files`;
const CATALOG = 'sku,name,price,cost_price\nA1,Shoe,40,22\n';
const csv = { name: 'catalog.csv', mimeType: 'text/csv', buffer: Buffer.from(CATALOG) };
const ARTIFACT = 'c'.repeat(32);

async function open(page: Page, step: Step): Promise<{ state: JourneyState; uploads: () => number }> {
  const state = await journeyHost(page, step);
  let uploads = 0;
  await page.route(url => url.pathname === `/api/sessions/brain%3A${WS}/attachments` || url.pathname === `/api/sessions/brain:${WS}/attachments`, route => {
    uploads += 1;
    return route.fulfill({ json: [{ artifact_ref: ARTIFACT, name: 'catalog.csv', tokens: 10 }] });
  });
  await page.route(url => url.pathname.startsWith('/api/knowledge/selections/'), route => {
    state.posts.push({ path: new URL(route.request().url()).pathname, body: route.request().postDataJSON() });
    return route.fulfill({ json: { job_id: 'b'.repeat(32) } });
  });
  moveTo(state, step);
  await page.goto(files);
  await expect(page.getByRole('region', { name: 'Documents for your agent' })).toBeVisible({ timeout: 15_000 });
  return { state, uploads: () => uploads };
}

test('a CSV is added in Advanced › Files: its internal columns are chosen first, then one upload, one hand-off and one selection', async ({ page }) => {
  const { state, uploads } = await open(page, 'live');
  await expect(page.getByRole('heading', { name: 'Files', level: 2 })).toBeVisible();
  await page.getByLabel('Add a document').setInputFiles(csv);
  const panel = page.getByRole('group', { name: 'Add this document' });
  await panel.getByRole('checkbox', { name: 'cost_price' }).check();
  expect(uploads(), 'nothing goes up before the click').toBe(0);
  expect(state.posts, 'nothing is decided before the click').toEqual([]);
  await panel.getByRole('button', { name: 'Add to the agent' }).click();
  await expect.poll(() => state.posts.filter(post => post.path === '/api/knowledge/selections/documents').length).toBe(1);
  expect(uploads()).toBe(1);
  const run = state.posts.find(post => /^\/api\/sessions\/.+\/runs$/.test(post.path))!;
  expect(run.path).toBe(`/api/sessions/brain%3A${WS}/runs`);
  expect(run.body.input).toBe(run.body.platform_text);   // Studio's own sentence, never the client's words
  expect(state.posts.find(post => post.path === '/api/knowledge/selections/documents')!.body).toEqual({ index: 'client-knowledge', run_id: 'run-2',
    artifact_id: ARTIFACT, internal_columns: ['cost_price'] });
});

test('attack: while the designer is working, a document chosen in Advanced › Files is not uploaded and starts nothing', async ({ page }) => {
  const { state, uploads } = await open(page, 'working');
  await page.getByLabel('Add a document').setInputFiles({ name: 'policy.md', mimeType: 'text/markdown', buffer: Buffer.from('# Returns') });
  await expect(page.getByRole('alert')).toContainText('The designer is still working');
  expect(uploads()).toBe(0);
  expect(state.posts).toEqual([]);
});

test('Persian: the Documents card in Advanced › Files reads right to left under the English files', async ({ page }) => {
  await page.addInitScript(() => localStorage.setItem('agentogami_studio_language', 'fa'));
  await journeyHost(page, 'live');
  await page.goto(files);
  const card = page.getByRole('region', { name: 'Documents for your agent' });
  await expect(card).toBeVisible({ timeout: 15_000 });
  expect(await card.evaluate(element => getComputedStyle(element).direction)).toBe('rtl');
  // the section's title reads in Persian (right to left); the files under it stay English and left to right
  expect(await page.getByRole('heading', { name: 'فایل‌ها', level: 2 }).evaluate(element => getComputedStyle(element).direction)).toBe('rtl');
  expect(await page.locator('.agent-advanced-tab').evaluate(element => getComputedStyle(element).direction)).toBe('ltr');
});
