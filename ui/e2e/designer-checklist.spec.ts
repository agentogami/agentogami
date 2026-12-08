import { expect, test, type Page } from '@playwright/test';
import { createServer, type ServerResponse } from 'node:http';
import { mkdirSync } from 'node:fs';
import { join } from 'node:path';
import { extraWorkspaceJson } from './api-fixtures';

// the designer's optional checklist. It reaches Studio as a `checklist` part of the saved design transcript (the host projects
// each `update_checklist` call; the call is stored before it runs). Studio shows the latest list of each run, reads the conversation
// again when a checklist call arrives on the live stream, keeps it after a reload, and shows nothing when the designer made none.

const workspace = 'ws_c1ec1c1ec1ec';
const PORT = 5796;
const FIRST = [{ text: 'Reading your 17 pages', status: 'in_progress' }, { text: 'Writing the report tool', status: 'pending' },
  { text: 'Trying it on your sample', status: 'pending' }];
const SECOND = [{ text: 'Reading your 17 pages', status: 'done' }, { text: 'Writing the report tool', status: 'in_progress' },
  { text: 'Trying it on your sample', status: 'pending' }];
const FA = [{ text: 'خواندن ۱۷ صفحهٔ شما', status: 'done' }, { text: 'نوشتن ابزار گزارش', status: 'in_progress' },
  { text: 'امتحان روی نمونهٔ شما', status: 'pending' }];
const ASK = 'Build me an agent that writes the weekly sales report from our export.';
const runResult = (status: string) => ({ run_id: 'r1', status, output: status === 'completed' ? 'The report tool is written.' : null, partial: null,
  limit_reason: null, verification_status: 'not_requested', pending_approvals: [], unresolved_operations: [],
  usage: { settled: { amount: 0, currency: 'USD' }, held: { amount: 0, currency: 'USD' } } });

type Items = typeof FIRST;
/** The saved transcript: the person's message, then one designer message per checklist call (its tool part and its checklist part). */
function transcript(lists: Items[], reply?: string) {
  return { session_id: `brain:${workspace}`, latest_run_id: 'r1', messages: [
    { role: 'user', parts: [{ kind: 'text', id: 'r1:0:0', text: ASK }] },
    ...lists.map((items, index) => ({ role: 'assistant', parts: [
      { kind: 'tool', name: 'update_checklist', args: {}, id: `r1:${index + 1}:0`, state: 'completed', output: null, error: null, compacted: false },
      { kind: 'checklist', id: `r1:${index + 1}:0:checklist`, items }] })),
    ...(reply ? [{ role: 'assistant', parts: [{ kind: 'text', id: `r1:${lists.length + 1}:0`, text: reply }] }] : [])] };
}

async function host(page: Page, state: { lists: Items[]; status: string; reply?: string }) {
  let reads = 0;
  await page.route('**/v1/**', route => route.fulfill({ json: { pending: [], agents: [], workspaces: [], choices: [] } }));
  await page.route(/\/api\//, route => {
    const path = new URL(route.request().url()).pathname;
    if (!path.startsWith('/api/')) return route.fallback();
    if (path.endsWith('/brain/transcript')) { reads++; return route.fulfill({ json: transcript(state.lists, state.reply) }); }
    if (path.endsWith('/files/design/proposed-spec.json')) return route.fulfill({ status: 404, json: { error: 'No saved proposal' } });
    if (path.endsWith('/designer/page-choice')) return route.fulfill({ status: 200, json: null });
    const extra = extraWorkspaceJson(path, workspace);   // the agent pane's reads (blueprint, review, knowledge): empty, not errors
    if (extra !== undefined) return route.fulfill({ json: extra });
    return route.fulfill({ json: path.endsWith('/mode') ? { session_id: `brain:${workspace}`, selected_mode: 'work', updated_at: null }
      : path.endsWith('/status') ? { workspace_id: workspace, client_agent_id: 'agent' }
      : path.endsWith('/composition') ? { report: { ok: false, refusals: [], composition: null, validation: null } }
      : path.endsWith('/spec/current') ? { version: null, resolved: null }
      : path === '/api/tasks' ? { tasks: [], can_control: false }
      : path === '/api/home' ? { agents: [] }
      : path === '/api/inbox' ? { count: 0, approvals: [], questions: [] }
      : path.includes('/brain/runs/') ? runResult(state.status) : {} });
  });
  // Real EventSource bytes, as busy-stopping.spec.ts does.
  const streams: ServerResponse[] = [];
  const server = createServer((_request, reply) => {
    streams.push(reply);
    reply.writeHead(200, { 'content-type': 'text/event-stream', 'access-control-allow-origin': `http://127.0.0.1:${PORT}` }); reply.write(': open\n\n');
  });
  await new Promise<void>(resolve => server.listen(0, '127.0.0.1', resolve));
  await page.route('**/api/runs/*/events?*', route => route.continue({ url: `http://127.0.0.1:${(server.address() as { port: number }).port}/r1` }));
  const send = (event: string, data: unknown) => { for (const stream of streams) stream.write(`event: ${event}\ndata: ${JSON.stringify(data)}\n\n`); };
  const close = async () => { for (const stream of streams) stream.destroy(); server.closeAllConnections(); await new Promise<void>(resolve => server.close(() => resolve())); };
  return { send, close, reads: () => reads, connected: () => streams.length > 0 };
}

const plan = (page: Page) => page.getByRole('region', { name: "The designer's plan" });

test("the client sees the designer's plan move live, one list per run, and it is still there after a reload", async ({ page }) => {
  const state = { lists: [] as Items[], status: 'running' };
  const server = await host(page, state);
  try {
    await page.goto(`/workspaces/${workspace}/studio?run=r1`);
    await expect(page.getByText(ASK)).toBeVisible();
    await expect.poll(server.connected).toBe(true);
    await expect(plan(page)).toHaveCount(0);
    // The designer writes its first list: the call is saved before it runs, and the live frame makes the page read the conversation again.
    state.lists = [FIRST];
    const before = server.reads();
    server.send('tool.started', { tool_call_id: 'c1', tool: 'update_checklist', preview: '{"items": [' });
    await expect.poll(server.reads).toBeGreaterThan(before);
    await expect(plan(page)).toBeVisible();
    await expect(plan(page)).toContainText("Designer's plan");
    await expect(plan(page)).toContainText('0 of 3 done');
    await expect(plan(page).locator('li[aria-current="step"]')).toHaveText(/Reading your 17 pages/);
    // A later call replaces it: still one list for the run, as the latest call left it.
    state.lists = [FIRST, SECOND];
    server.send('tool.completed', { tool_call_id: 'c1', tool: 'update_checklist', duration: 0.01, error: false, preview: 'Checklist shown' });
    server.send('tool.started', { tool_call_id: 'c2', tool: 'update_checklist', preview: '{"items": [' });
    await expect(plan(page)).toContainText('1 of 3 done');
    await expect(plan(page)).toHaveCount(1);
    await expect(plan(page).locator('li[aria-current="step"]')).toHaveText(/Writing the report tool/);
    await expect(plan(page).getByText('Done', { exact: true })).toBeAttached();   // each line's state is words for a screen reader
    // The turn ends; a reload reads the saved conversation and the list is still there.
    state.status = 'completed'; state.reply = 'The report tool is written.';
    server.send('run.completed', { run_id: 'r1', type: 'run.completed', seq: 1, ts: new Date().toISOString(), payload: {} });
    await page.reload();
    await expect(plan(page)).toBeVisible();
    await expect(plan(page)).toContainText('1 of 3 done');
    await expect(plan(page).locator('.designer-checklist-spin')).toHaveCount(0);   // nothing turns once its run has ended
  } finally { await server.close(); }
});

test('a short exchange shows no plan', async ({ page }) => {
  const server = await host(page, { lists: [], status: 'completed', reply: 'We open at nine.' });
  try {
    await page.goto(`/workspaces/${workspace}/studio?run=r1`);
    await expect(page.getByText('We open at nine.')).toBeVisible();
    await expect(plan(page)).toHaveCount(0);
  } finally { await server.close(); }
});

test('the plan reads right to left in Persian', async ({ page }) => {
  await page.addInitScript(() => localStorage.setItem('agentogami_studio_language', 'fa'));
  const server = await host(page, { lists: [FA], status: 'running' });
  try {
    await page.goto(`/workspaces/${workspace}/studio?run=r1`);
    const region = page.getByRole('region', { name: 'برنامهٔ کار طراح' });
    await expect(region).toBeVisible();
    await expect(region).toContainText('۱ از ۳ انجام شد');
    await expect(region.locator('li[aria-current="step"]')).toHaveText(/نوشتن ابزار گزارش/);
  } finally { await server.close(); }
});

// Screenshots for the review: the same running turn before (no checklist: what the client saw) and after, both themes, both widths,
// English and Persian. Only when CHECKLIST_SHOTS_DIR names a folder.
const shots = process.env.CHECKLIST_SHOTS_DIR;
for (const language of ['en', 'fa'] as const) test(`screenshots ${language}`, async ({ page }) => {
  test.skip(!shots, 'CHECKLIST_SHOTS_DIR not set');
  mkdirSync(shots!, { recursive: true });
  if (language === 'fa') await page.addInitScript(() => localStorage.setItem('agentogami_studio_language', 'fa'));
  const state = { lists: [] as Items[], status: 'running' };
  const server = await host(page, state);
  try {
    for (const scene of ['before', 'after'] as const) for (const width of [1440, 390] as const) for (const theme of ['dark', 'light'] as const) {
      state.lists = scene === 'after' ? [language === 'fa' ? FA : SECOND] : [];
      await page.addInitScript(value => localStorage.setItem('agentogami_theme', value), theme);
      await page.emulateMedia({ colorScheme: theme, reducedMotion: 'reduce' });
      await page.setViewportSize({ width, height: width === 390 ? 844 : 900 });
      await page.goto(`/workspaces/${workspace}/studio?run=r1`);
      await expect(page.getByText(ASK)).toBeVisible();
      if (scene === 'after') await expect(page.locator('.designer-checklist')).toBeVisible();
      else await expect(page.locator('.designer-checklist')).toHaveCount(0);
      await page.screenshot({ path: join(shots!, `${scene}-${language}-${width}-${theme}.png`), fullPage: false });
    }
  } finally { await server.close(); }
});
