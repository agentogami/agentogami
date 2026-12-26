import { expect, test } from '@playwright/test';
import { writeFileSync } from 'node:fs';
import { viewAs } from './view-as';

// Quick win 4 (UI review 2026-11-29): the Chat | Work switch is an Advanced-view control, so these journeys start in Advanced.
test.beforeEach(async ({ page }) => { await viewAs(page, 'advanced'); });

// Try goes on with a run's chat only once the host's record of that chat shows the run as its last turn, so what the agent is sent
// next is what the person sees. A page opened on a run therefore reads this before it offers to run the request again.
const tryChat = (session: string, question: string) => ({ source: 'test', state: { state: 'ok' }, conversation: {
  session_id: session, source: 'test', truncated: false, total_turns: 1, turns: [{ run_id: 'chat', question, answer: '', state: 'done' }] } });

for (const designer of [false, true]) test(`T05.31 ${designer ? 'designer' : 'agent'} uses only a validated retained request`, async ({ page }) => {
  const workspace = 'ws_123456789abc';
  const session = `${designer ? 'brain' : 'agent'}:${workspace}`;
  const original = { run_id: 'chat', session_id: session, mode: 'chat',
    input: '  Keep the exact original.\nIncluding these spaces.  ', attachment_refs: ['a'.repeat(32)] };
  const result = { run_id: 'chat', status: 'completed', output: { required_capability: 'tasks' }, partial: null,
    limit_reason: null, verification_status: 'not_requested', pending_approvals: [], unresolved_operations: [],
    usage: { settled: { amount: 0, currency: 'USD' }, held: { amount: 0, currency: 'USD' } } };
  let projected: unknown = original;
  let output: unknown = result.output;
  const posts: Record<string, unknown>[] = [];
  await page.route('**/v1/**', route => route.fulfill({ json: { pending: [], agents: [], workspaces: [], choices: [] } }));
  await page.route(/\/api\//, route => {
    const path = new URL(route.request().url()).pathname;
    if (!path.startsWith('/api/')) return route.fallback();
    if (route.request().method() === 'POST') {
      posts.push(route.request().postDataJSON());
      return route.fulfill({ status: 202, json: { run_id: 'work' } });
    }
    return route.fulfill({ json: path.includes('/conversations/test/') ? tryChat(session, original.input)
      : path.endsWith('/brain/transcript') ? { session_id: session, latest_run_id: 'chat', messages: [] }
      : path.endsWith('/mode') ? { session_id: session, selected_mode: route.request().method() === 'PUT' ? 'work' : 'chat', updated_at: null }
      : path.endsWith('/status') ? { workspace_id: workspace, client_agent_id: 'agent' }
      : path.endsWith('/composition') ? { report: { ok: false, refusals: [], composition: null, validation: null } }
      : path === '/api/home' ? { agents: [] } : path === '/api/inbox' ? { count: 0, approvals: [], questions: [] }
      : path.endsWith('/runs/work') ? { ...result, run_id: 'work', output: 'Explicit Work confirmed.' }
      : path.endsWith('/runs/chat') ? { ...result, output, original_request: projected } : {} });
  });
  await page.goto(`/workspaces/${workspace}/${designer ? 'studio' : 'try'}?run=chat`);
  const explicit = page.getByRole('button', { name: 'Switch to Work and run', exact: true });
  await expect(explicit).toBeEnabled();
  expect(posts).toEqual([]);
  // The turn has been read: Try says Done, and Brain folds a finished turn that asks for nothing into its run summary.
  const turnRead = designer ? page.getByRole('group', { name: 'Run summary' }).getByText('Saved', { exact: true })
    : page.getByRole('status').filter({ hasText: 'Done' });
  for (const invalid of [null, { ...original, run_id: 'other' }, { ...original, session_id: 'other' },
    { ...original, mode: 'work' }, { ...original, input: '' }, { ...original, attachment_refs: ['bad'] },
    { ...original, attachment_refs: Array(9).fill('a'.repeat(32)) }]) {
    projected = invalid;
    await page.reload();
    await expect(turnRead).toBeVisible();
    await expect(explicit, JSON.stringify(invalid)).toHaveCount(0);
    expect(posts).toEqual([]);
  }
  projected = original; output = { required_capability: 'tasks', input: 'model replacement' };
  await page.reload();
  await expect(turnRead).toBeVisible();
  await expect(explicit).toHaveCount(0);
  output = result.output;
  await page.reload();
  await expect(explicit).toBeEnabled();
  const box = page.getByRole('textbox', { name: designer ? 'Message Brain' : 'Message your agent' });
  await box.fill(original.input);
  await explicit.evaluate((button: HTMLButtonElement) => { button.click(); button.click(); });
  await expect(page.getByText('Explicit Work confirmed.', { exact: true })).toBeVisible();
  expect(posts).toEqual([{ input: original.input, attachment_refs: original.attachment_refs, mode: 'work', request_key: expect.any(String) }]);
  await expect(box).toHaveValue(original.input);
});

for (const designer of [false, true]) for (const refusal of ['busy', 'uncertain']) test(`T05.31 ${designer ? 'designer' : 'agent'} preserves identical later draft through ${refusal} retry`, async ({ page }) => {
  const workspace = 'ws_123456789abc';
  const session = `${designer ? 'brain' : 'agent'}:${workspace}`;
  const input = 'Identical later draft';
  const original = { run_id: 'chat', session_id: session, mode: 'chat', input, attachment_refs: ['a'.repeat(32)] };
  const posts: unknown[] = [];
  let latest = 'chat';
  let release!: () => void;
  const competing = new Promise<void>(resolve => { release = resolve; });
  let competingRead = false;
  await page.route('**/v1/**', route => route.fulfill({ json: { pending: [], agents: [], workspaces: [], choices: [] } }));
  await page.route(/\/api\//, async route => {
    const path = new URL(route.request().url()).pathname;
    if (!path.startsWith('/api/')) return route.fallback();
    if (route.request().method() === 'POST') {
      posts.push(route.request().postDataJSON());
      if (posts.length === 1) {
        if (refusal === 'uncertain') return route.abort('failed');
        latest = 'competing';
        return route.fulfill({ status: 409, json: { kind: 'session_busy', active_run_id: latest, status: 'running' } });
      }
      latest = 'work';
      return route.fulfill({ status: 202, json: { run_id: latest } });
    }
    if (path.endsWith('/runs/competing')) { competingRead = true; await competing; }
    return route.fulfill({ json: path.includes('/conversations/test/') ? tryChat(session, input)
      : path.endsWith('/brain/transcript') ? { session_id: session, latest_run_id: latest, messages: [] }
      : path.endsWith('/mode') ? { session_id: session, selected_mode: 'work', updated_at: null }
      : path.endsWith('/status') ? { workspace_id: workspace, client_agent_id: 'agent' }
      : path.endsWith('/composition') ? { report: { ok: false, refusals: [], composition: null, validation: null } }
      : path === '/api/home' ? { agents: [] } : path === '/api/inbox' ? { count: 0, approvals: [], questions: [] }
      : path.includes('/runs/') ? { run_id: path.split('/').at(-1), status: 'completed', partial: null,
        pending_approvals: [], unresolved_operations: [], output: path.endsWith('/chat') ? { required_capability: 'tasks' }
          : path.endsWith('/competing') ? 'Competing finished.' : 'Explicit retry confirmed.',
        ...(path.endsWith('/chat') ? { original_request: original } : {}) } : {} });
  });
  await page.goto(`/workspaces/${workspace}/${designer ? 'studio' : 'try'}?run=chat`);
  const box = page.getByRole('textbox', { name: designer ? 'Message Brain' : 'Message your agent' });
  await box.fill(input);
  await page.getByRole('button', { name: 'Switch to Work and run', exact: true }).click();
  try {
    if (refusal === 'uncertain') {
      await expect(page.getByRole('button', { name: 'Retry sending', exact: true })).toBeVisible();
      await expect(box).toHaveValue(input);
      await page.getByRole('button', { name: 'Retry sending', exact: true }).click();
    } else {
      await expect.poll(() => competingRead).toBe(true);
      await expect(page.getByLabel('Queued messages')).toContainText(input);
      await expect(box).toHaveValue(input);
      expect(posts).toHaveLength(1);
      release?.();
      await expect(page).toHaveURL(/run=competing/);
    }
    await expect(page.getByText('Explicit retry confirmed.', { exact: true })).toBeVisible();
    expect(posts).toHaveLength(2);
    expect(posts[1]).toEqual(posts[0]);
    expect(posts[0]).toEqual({ input, mode: 'work', attachment_refs: original.attachment_refs, request_key: expect.any(String) });
    await expect(box).toHaveValue(input);
  } finally { release?.(); }
});

test('T05.31 pending manual mode save holds the explicit Work action without starting', async ({ page }) => {
  const workspace = 'ws_123456789abc';
  const session = `brain:${workspace}`;
  let release: (() => void) | undefined;
  const posts: unknown[] = [];
  await page.route('**/v1/**', route => route.fulfill({ json: { pending: [], agents: [], workspaces: [], choices: [] } }));
  await page.route(/\/api\//, async route => {
    const path = new URL(route.request().url()).pathname;
    if (!path.startsWith('/api/')) return route.fallback();
    if (route.request().method() === 'POST') posts.push(route.request().postDataJSON());
    if (path.endsWith('/mode') && route.request().method() === 'PUT') {
      await new Promise<void>(resolve => { release = resolve; });
      return route.fulfill({ status: 503, json: { error: 'Manual mode selection failed. Try again.' } });
    }
    return route.fulfill({ json: path.endsWith('/brain/transcript') ? { session_id: session, latest_run_id: 'chat', messages: [] }
      : path.endsWith('/mode') ? { session_id: session, selected_mode: 'chat', updated_at: null }
      : path.endsWith('/composition') ? { report: { ok: false, refusals: [], composition: null, validation: null } }
      : path === '/api/home' ? { agents: [] } : path === '/api/inbox' ? { count: 0, approvals: [], questions: [] }
      : path.endsWith('/runs/chat') ? { run_id: 'chat', status: 'completed', output: { required_capability: 'tasks' },
        partial: null, pending_approvals: [], unresolved_operations: [],
        original_request: { run_id: 'chat', session_id: session, mode: 'chat', input: 'Retain this original.', attachment_refs: [] } } : {} });
  });
  await page.goto(`/workspaces/${workspace}/studio?run=chat`);
  const explicit = page.getByRole('button', { name: 'Switch to Work and run', exact: true });
  await expect(explicit).toBeEnabled();
  const modes = page.getByRole('group', { name: 'Mode for the next run' });
  await modes.getByRole('button', { name: 'Work', exact: true }).click();
  try {
    await expect.poll(() => Boolean(release)).toBe(true);
    await expect(explicit).toBeDisabled();
    expect(posts).toEqual([]);
    release?.();
    await expect(page.getByText('Manual mode selection failed. Try again.', { exact: true })).toBeVisible();
    await expect(explicit).toBeEnabled();
    await expect(modes.getByRole('button', { name: 'Chat', exact: true })).toHaveAttribute('aria-pressed', 'true');
    expect(posts).toEqual([]);
  } finally { release?.(); }
});

test('T05.31 native explicit Work keeps original input and one key through double click and lost acknowledgment', async ({ page, request }, info) => {
  const designer = process.env.STUDIO_NATIVE_KIND !== 'agent';
  const base = process.env.STUDIO_NATIVE_BASE!;
  const workspace = process.env.STUDIO_NATIVE_WORKSPACE!;
  const token = process.env.STUDIO_NATIVE_TOKEN!;
  const otherToken = process.env.STUDIO_NATIVE_OTHER_TOKEN!;
  const original = 'Keep this exact request.\nPrepare the report.';
  const headers = { Authorization: `Bearer ${token}` };
  await page.addInitScript(value => localStorage.setItem('agentogami_token', value), token);
  await page.route('**/v1/**', route => {
    expect(route.request().method()).toBe('GET');
    return route.fulfill({ json: { pending: [], agents: [], workspaces: [], choices: [] } });
  });
  const admissions: { input: string; mode?: string; request_key: string }[] = [];
  const ids: string[] = [];
  await page.route(designer ? '**/api/sessions/**/runs' : '**/api/workspaces/*/agent/runs', async route => {
    admissions.push(route.request().postDataJSON());
    const response = await route.fetch();
    expect(response.status()).toBe(202);
    ids.push((await response.json()).run_id);
    if (admissions.length === 2) return route.abort('failed');
    return route.fulfill({ response });
  });
  await page.goto(`/workspaces/${workspace}/${designer ? 'studio' : 'try'}`);
  if (designer) await expect(page.getByRole('button', { name: 'Chat', exact: true })).toHaveAttribute('aria-pressed', 'true');
  const box = page.getByRole('textbox', { name: designer ? 'Message Brain' : 'Message your agent' });
  // The first paint on a fresh tree can be followed by one Vite dependency re-optimisation reload that drops a
  // chosen file: choose again until the chip appears (the same bytes give the same ref, so a repeat adds nothing).
  await expect(async () => {
    await page.getByLabel('Choose attachment files').setInputFiles({ name: 'facts.txt', mimeType: 'text/plain', buffer: Buffer.from('Original facts.') });
    await expect(page.getByText(/facts\.txt · \d+ tokens/)).toBeVisible({ timeout: 3000 });
  }).toPass({ timeout: 20000 });
  await box.fill(original);
  await page.getByRole('button', { name: 'Send', exact: true }).click();
  const explicit = page.getByRole('button', { name: 'Switch to Work and run', exact: true });
  await expect(explicit).toBeVisible();
  await expect(page.getByText(/This request needs to run a task, which only Work mode can do\. Your original message is kept\./)).toBeVisible();
  expect(admissions).toHaveLength(1);
  await page.reload();
  await expect(explicit).toBeVisible();
  expect(admissions).toHaveLength(1);
  await box.fill(original);

  // A failed selection cannot authorize a start or consume the retained input.
  await page.route('**/api/workspaces/**/sessions/**/mode', route => route.request().method() === 'PUT'
    ? route.fulfill({ status: 503, json: { error: 'Work selection is unavailable. Try again.' } })
    : route.continue());
  await explicit.click();
  await expect(page.getByText('Work selection is unavailable. Try again.', { exact: true })).toBeVisible();
  expect(admissions).toHaveLength(1);
  await expect(box).toHaveValue(original);
  await page.unroute('**/api/workspaces/**/sessions/**/mode');

  let releaseMode!: () => void;
  const modeHeld = new Promise<void>(resolve => { releaseMode = resolve; });
  let modeSaved = false;
  await page.route('**/api/workspaces/**/sessions/**/mode', async route => {
    if (route.request().method() !== 'PUT') return route.continue();
    const response = await route.fetch();
    expect(response.status()).toBe(200);
    modeSaved = true;
    await modeHeld;
    return route.fulfill({ response });
  });
  // The button is disabled while the page reads the conversation or the mode again; a script click on a disabled button does nothing,
  // so wait for what the person would wait for before the double click (a script click skips Playwright's own wait).
  await expect(explicit).toBeEnabled();
  await explicit.evaluate((button: HTMLButtonElement) => { button.click(); button.click(); });
  await expect.poll(() => modeSaved).toBe(true);
  if (designer) await expect(page.getByRole('group', { name: 'Mode for the next run' }).getByRole('button', { name: 'Work', exact: true })).toBeDisabled();
  await expect(page.getByRole('button', { name: 'Send', exact: true })).toBeDisabled();
  expect(admissions).toHaveLength(1);
  // The old authenticated action must stop after a token revision even when
  // its real mode-save response arrives successfully after disposal.
  await page.evaluate(value => {
    localStorage.setItem('agentogami_token', value);
    window.dispatchEvent(new StorageEvent('storage', { key: 'agentogami_token', storageArea: localStorage }));
  }, otherToken);
  await expect(page.getByText(designer ? 'Design conversation unavailable' : 'Agent unavailable', { exact: true })).toBeVisible();
  const savedResponse = page.waitForResponse(response => response.request().method() === 'PUT' && response.url().endsWith('/mode'));
  releaseMode();
  await savedResponse;
  expect(admissions).toHaveLength(1);
  await page.unroute('**/api/workspaces/**/sessions/**/mode');
  await page.evaluate(value => {
    localStorage.setItem('agentogami_token', value);
    window.dispatchEvent(new StorageEvent('storage', { key: 'agentogami_token', storageArea: localStorage }));
  }, token);
  await expect(explicit).toBeVisible();
  await box.fill(original);
  await expect(explicit).toBeEnabled();   // after the token switch back the page reads the conversation and the mode again
  await explicit.evaluate((button: HTMLButtonElement) => { button.click(); button.click(); });
  await expect(page.getByRole('button', { name: 'Retry sending', exact: true })).toBeVisible();
  expect(admissions).toHaveLength(2);
  await page.getByRole('button', { name: 'Retry sending', exact: true }).click();
  await expect(page.getByText('Requested Work run completed.', { exact: true })).toHaveCount(1);
  expect(admissions).toHaveLength(3);
  expect(admissions[1]).toEqual({ ...admissions[0], mode: 'work', request_key: expect.any(String) });
  expect(admissions[1].request_key).not.toBe(admissions[0].request_key);
  expect(admissions[2]).toEqual(admissions[1]);
  expect(ids[1]).toBe(ids[2]);
  await expect(box).toHaveValue(original);
  const selection = await request.get(`${base}/api/workspaces/${workspace}/sessions/${designer ? 'brain' : 'agent'}:${workspace}/mode`, { headers });
  expect((await selection.json()).selected_mode).toBe('work');
  await page.screenshot({ path: info.outputPath('explicit-work.png'), fullPage: true });
  writeFileSync(info.outputPath('observations.json'), JSON.stringify({ admissions, ids }, null, 2));
});
