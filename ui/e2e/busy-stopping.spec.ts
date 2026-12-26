import { expect, test, type Page } from '@playwright/test';
import { createServer, type ServerResponse } from 'node:http';
import { viewAs } from './view-as';

// Quick win 4 (UI review 2026-11-29): the Chat | Work switch is an Advanced-view control, so these journeys start in Advanced.
test.beforeEach(async ({ page }) => { await viewAs(page, 'advanced'); });

const workspace = 'ws_123456789abc';
const result = { run_id: 'active', status: 'running', output: null, partial: null,
  limit_reason: null, verification_status: 'not_requested', pending_approvals: [], unresolved_operations: [],
  usage: { settled: { amount: 0, currency: 'USD' }, held: { amount: 0, currency: 'USD' } } };

async function shell(page: Page) {
  await page.route('**/v1/**', route => route.fulfill({ json: { pending: [], agents: [], workspaces: [], choices: [] } }));
  await page.route(/\/api\//, route => {
    const path = new URL(route.request().url()).pathname;
    if (!path.startsWith('/api/')) return route.fallback();
    return route.fulfill({ json: path.endsWith('/brain/transcript') ? { session_id: `brain:${workspace}`, latest_run_id: 'active', messages: [] }
      : path.endsWith('/mode') ? { session_id: `brain:${workspace}`, selected_mode: 'chat', updated_at: null }
      : path.endsWith('/status') ? { workspace_id: workspace, client_agent_id: 'agent' }
      : path.endsWith('/composition') ? { report: { ok: false, refusals: [], composition: null, validation: null } }
      : path.endsWith('/spec/current') ? { version: null, resolved: null }
      : path === '/api/home' ? { agents: [] }
      : path === '/api/inbox' ? { count: 0, approvals: [], questions: [] }
      : path.includes('/runs/') ? result : {} });
  });
}

for (const designer of [false, true]) for (const initial of [false, true]) test(`T05.32a ${designer ? 'designer' : 'agent'} follows competing run and automatically drains exact busy request${initial ? ' without initial cursor' : ''}`, async ({ page }) => {
  await shell(page);
  let terminal = false;
  let competingTerminal = false;
  let releaseTerminal: (() => void) | undefined;
  let latestRun = initial ? null : 'active';
  const posts: unknown[] = [];
  const cancelled: string[] = [];
  await page.route('**/api/workspaces/*/brain/transcript', route => route.fulfill({ json: {
    session_id: `brain:${workspace}`, latest_run_id: latestRun, messages: [],
  } }));
  await page.route('**/api/sessions/*/attachments', route => route.fulfill({ status: 201, json: [
    { artifact_ref: 'a'.repeat(32), name: 'exact.txt', tokens: 5 },
  ] }));
  await page.route('**/api/runs/*/cancel', route => {
    cancelled.push(new URL(route.request().url()).pathname.split('/').at(-2)!);
    return route.fulfill({ status: 202, json: {} });
  });
  await page.route(designer ? '**/api/sessions/**/runs' : '**/api/workspaces/*/agent/runs', route => {
    posts.push(route.request().postDataJSON());
    latestRun = posts.length === 1 ? 'other' : 'next';
    return posts.length === 1 ? route.fulfill({ status: 409, json: { kind: 'session_busy', active_run_id: 'other', status: 'running' } })
      : route.fulfill({ status: 202, json: { run_id: 'next' } });
  });
  await page.route(designer ? '**/api/workspaces/*/brain/runs/*' : '**/api/workspaces/*/agent/runs/*', async route => {
    const id = new URL(route.request().url()).pathname.split('/').at(-1);
    if (id === 'other' && competingTerminal) await new Promise<void>(resolve => { releaseTerminal = resolve; });
    return route.fulfill({ json: { ...result, run_id: id, status: (id === 'active' && terminal) || (id === 'other' && competingTerminal) ? 'completed' : 'running' } });
  });
  // Real EventSource bytes reuse the existing native console transport seam.
  const responses = new Map<string, ServerResponse>();
  const server = createServer((request, reply) => { responses.set(request.url!.slice(1), reply); reply.writeHead(200, {
    'content-type': 'text/event-stream', 'access-control-allow-origin': 'http://127.0.0.1:5193' }); reply.write(': open\n\n'); });
  await new Promise<void>(resolve => server.listen(0, '127.0.0.1', resolve));
  await page.route('**/api/runs/*/events?*', route => route.continue({ url: `http://127.0.0.1:${(server.address() as {port: number}).port}/${new URL(route.request().url()).pathname.split('/').at(-2)}` }));
  try {
    await page.goto(`/workspaces/${workspace}/${designer ? 'studio' : 'try'}${initial ? '' : '?run=active'}`);
    if (!initial) await expect.poll(() => responses.has('active')).toBe(true);
    await expect(page.getByRole('button', { name: 'Attach files', exact: true })).toBeEnabled();   // the conversation and mode are read: only then are files taken
    await page.getByLabel('Choose attachment files').setInputFiles({ name: 'exact.txt', mimeType: 'text/plain', buffer: Buffer.from('exact') });
    await expect(page.getByText('exact.txt · 5 tokens', { exact: true })).toBeVisible();
    const box = page.getByRole('textbox', { name: designer ? 'Message Brain' : 'Message your agent' });
    await box.fill('Keep this exact queued request'); await box.press('Enter');
    await expect(page.getByLabel('Queued messages')).toContainText('Keep this exact queued request');
    if (!initial) {
      expect(posts).toEqual([]);
      await expect(page.getByRole('button', { name: 'Stop', exact: true })).toBeEnabled();
      terminal = true;
      responses.get('active')!.write(`id: 1\nevent: run.completed\ndata: ${JSON.stringify({ run_id: 'active', type: 'run.completed', seq: 1, payload: {} })}\n\n`);
    }
    await expect.poll(() => posts.length).toBe(1);
    await expect(page.getByLabel('Queued messages')).toContainText('Keep this exact queued request');
    await expect.poll(() => responses.has('other')).toBe(true);
    await expect(page).toHaveURL(/run=other/);
    await box.fill('Keep my later draft separate');
    await page.getByRole('button', { name: 'Stop', exact: true }).click();
    await expect.poll(() => cancelled).toEqual(['other']);
    expect(posts).toHaveLength(1);
    competingTerminal = true;
    // A terminal event alone is insufficient before the authoritative GET settles.
    responses.get('other')!.write(`id: 1\nevent: run.completed\ndata: ${JSON.stringify({ run_id: 'other', type: 'run.completed', seq: 1, payload: {} })}\n\n`);
    await expect.poll(() => Boolean(releaseTerminal)).toBe(true);
    await expect(page.getByRole('button', { name: 'Stopping', exact: true })).toBeDisabled();
    expect(posts).toHaveLength(1);
    releaseTerminal!();
    await expect.poll(() => posts.length).toBe(2);
    expect(posts[1]).toEqual(posts[0]);
    expect(posts[0]).toMatchObject({ input: 'Keep this exact queued request', attachment_refs: ['a'.repeat(32)], request_key: expect.any(String) });
    await expect(page.getByLabel('Queued messages')).toHaveCount(0);
    await expect(box).toHaveValue('Keep my later draft separate');
  } finally { for (const response of responses.values()) response.destroy(); server.closeAllConnections(); await new Promise<void>(resolve => server.close(() => resolve())); }
});

for (const designer of [false, true]) test(`T05.32 ${designer ? 'designer history' : 'agent cursor'} advances during busy validation without stranding its refused request`, async ({ page }) => {
  await shell(page);
  let latestRun: string | null = null;
  let terminal = false;
  let releaseValidation: (() => void) | undefined;
  let validationReturned = false;
  let reads = 0;
  const posts: unknown[] = [];
  await page.route('**/api/workspaces/*/brain/transcript', route => route.fulfill({ json: {
    session_id: `brain:${workspace}`, latest_run_id: latestRun, messages: [],
  } }));
  await page.route('**/api/sessions/*/attachments', route => route.fulfill({ status: 201, json: [
    { artifact_ref: 'b'.repeat(32), name: 'race.txt', tokens: 4 },
  ] }));
  await page.route(designer ? '**/api/sessions/*/runs' : '**/api/workspaces/*/agent/runs', route => {
    posts.push(route.request().postDataJSON()); latestRun = posts.length === 1 ? 'other' : 'next';
    return posts.length === 1 ? route.fulfill({ status: 409, json: { kind: 'session_busy', active_run_id: 'other' } })
      : route.fulfill({ status: 202, json: { run_id: 'next' } });
  });
  await page.route(designer ? '**/api/workspaces/*/brain/runs/*' : '**/api/workspaces/*/agent/runs/*', async route => {
    const id = new URL(route.request().url()).pathname.split('/').at(-1);
    if (id === 'other' && ++reads === 1) {
      await new Promise<void>(resolve => { releaseValidation = resolve; }); validationReturned = true;
    }
    await route.fulfill({ json: { ...result, run_id: id, status: id === 'other' && terminal ? 'completed' : 'running' } });
  });
  const responses = new Map<string, ServerResponse>();
  const server = createServer((request, reply) => { responses.set(request.url!.slice(1), reply); reply.writeHead(200, {
    'content-type': 'text/event-stream', 'access-control-allow-origin': 'http://127.0.0.1:5193' }); reply.write(': open\n\n'); });
  await new Promise<void>(resolve => server.listen(0, '127.0.0.1', resolve));
  await page.route('**/api/runs/*/events?*', route => route.continue({ url: `http://127.0.0.1:${(server.address() as {port: number}).port}/${new URL(route.request().url()).pathname.split('/').at(-2)}` }));
  try {
    await page.goto(`/workspaces/${workspace}/${designer ? 'studio' : 'try'}`);
    await expect(page.getByRole('button', { name: 'Attach files', exact: true })).toBeEnabled();
    await page.getByLabel('Choose attachment files').setInputFiles({ name: 'race.txt', mimeType: 'text/plain', buffer: Buffer.from('race') });
    await expect(page.getByText('race.txt · 4 tokens', { exact: true })).toBeVisible();
    const box = page.getByRole('textbox', { name: designer ? 'Message Brain' : 'Message your agent' });
    await box.fill('Retain the exact refused request through refresh'); await box.press('Enter');
    await expect.poll(() => Boolean(releaseValidation)).toBe(true);
    await expect(page.getByLabel('Queued messages')).toContainText('Retain the exact refused request through refresh');
    if (designer) {
      const refreshed = page.waitForResponse(response => response.url().endsWith('/brain/transcript'));
      await page.evaluate(() => { window.dispatchEvent(new Event('offline')); window.dispatchEvent(new Event('online')); });
      await refreshed;
    } else await page.evaluate(() => {
      // Model an in-document browser history navigation to the current run.
      window.history.pushState({}, '', '?run=other'); window.dispatchEvent(new PopStateEvent('popstate'));
    });
    await expect.poll(() => responses.has('other')).toBe(true);
    await expect(page.getByRole('button', { name: 'Stop', exact: true })).toBeEnabled();
    expect(posts).toHaveLength(1);
    releaseValidation!();
    await expect.poll(() => validationReturned).toBe(true);
    await expect(page.getByRole('button', { name: 'Attach files', exact: true })).toBeEnabled();
    await box.fill('Preserved later draft');
    terminal = true;
    responses.get('other')!.write(`id: 1\nevent: run.completed\ndata: ${JSON.stringify({ run_id: 'other', type: 'run.completed', seq: 1, payload: {} })}\n\n`);
    await expect.poll(() => posts.length).toBe(2);
    expect(posts[1]).toEqual(posts[0]);
    expect(posts[0]).toMatchObject({ input: 'Retain the exact refused request through refresh', attachment_refs: ['b'.repeat(32)], request_key: expect.any(String) });
    await expect(page.getByLabel('Queued messages')).toHaveCount(0);
    await expect(box).toHaveValue('Preserved later draft');
  } finally { for (const response of responses.values()) response.destroy(); server.closeAllConnections(); await new Promise<void>(resolve => server.close(() => resolve())); }
});

for (const designer of [false, true]) test(`T05.32 ${designer ? 'designer' : 'agent'} discards delayed busy handoff after auth disposal`, async ({ page }) => {
  await shell(page);
  let release: (() => void) | undefined;
  let posts = 0;
  let changedAuth = false;
  await page.route('**/api/workspaces/*/brain/transcript', route => route.fulfill({ json: {
    session_id: `brain:${workspace}`, latest_run_id: posts && !changedAuth ? 'other' : null, messages: [],
  } }));
  await page.route(designer ? '**/api/sessions/*/runs' : '**/api/workspaces/*/agent/runs', route => {
    posts++;
    return route.fulfill({ status: 409, json: { kind: 'session_busy', active_run_id: 'other' } });
  });
  await page.route(designer ? '**/api/workspaces/*/brain/runs/other' : '**/api/workspaces/*/agent/runs/other', async route => {
    await new Promise<void>(resolve => { release = resolve; });
    await route.fulfill({ json: { ...result, run_id: 'other' } });
  });
  await page.route('**/api/runs/*/events?*', route => route.abort());
  await page.goto(`/workspaces/${workspace}/${designer ? 'studio' : 'try'}`);
  const box = page.getByRole('textbox', { name: designer ? 'Message Brain' : 'Message your agent' });
  await expect(page.getByRole('button', { name: 'Attach files', exact: true })).toBeEnabled();
  await box.fill('Old principal request'); await box.press('Enter');
  await expect.poll(() => Boolean(release)).toBe(true);
  await expect(page.getByLabel('Queued messages')).toContainText('Old principal request');
  // Storage events exercise the same revision seam as changing credentials.
  changedAuth = true;
  await page.evaluate(() => {
    localStorage.setItem('agentogami_token', 'offline-test-new-principal');
    window.dispatchEvent(new StorageEvent('storage', { key: 'agentogami_token' }));
  });
  await expect(page.getByLabel('Queued messages')).toHaveCount(0);
  const settled = page.waitForResponse(response => response.url().endsWith('/runs/other'));
  release!(); await settled;
  await expect(page).not.toHaveURL(/run=other/);
  expect(posts).toBe(1);
});

test('T05.32 designer holds busy request when canonical session changes during validation', async ({ page }) => {
  await shell(page);
  let sessionId = `brain:${workspace}`;
  let release: (() => void) | undefined;
  let posts = 0;
  await page.route('**/api/workspaces/*/brain/transcript', route => route.fulfill({ json: {
    session_id: sessionId, latest_run_id: null, messages: [],
  } }));
  await page.route('**/api/workspaces/*/sessions/*/mode', route => route.fulfill({ json: {
    session_id: sessionId, selected_mode: 'chat', updated_at: null,
  } }));
  await page.route('**/api/sessions/*/runs', route => {
    posts++;
    return route.fulfill({ status: 409, json: { kind: 'session_busy', active_run_id: 'other' } });
  });
  await page.route('**/api/workspaces/*/brain/runs/other', async route => {
    await new Promise<void>(resolve => { release = resolve; });
    await route.fulfill({ json: { ...result, run_id: 'other', status: 'completed' } });
  });
  await page.route('**/api/runs/*/events?*', route => route.abort());
  await page.goto(`/workspaces/${workspace}/studio`);
  await expect(page.getByRole('button', { name: 'Attach files', exact: true })).toBeEnabled();
  const box = page.getByRole('textbox', { name: 'Message Brain' });
  await box.fill('Held in the original conversation'); await box.press('Enter');
  await expect.poll(() => Boolean(release)).toBe(true);
  sessionId = `session_${'e'.repeat(32)}`;
  const fresh = page.waitForResponse(response => response.url().includes(`/sessions/${sessionId}/mode`));
  await page.evaluate(() => { window.dispatchEvent(new Event('offline')); window.dispatchEvent(new Event('online')); });
  await fresh;
  await expect(page.getByText('Your queued message is held for its original conversation.', { exact: true })).toBeVisible();
  const settled = page.waitForResponse(response => response.url().endsWith('/runs/other'));
  release!(); await settled;
  await expect(page).not.toHaveURL(/run=other/);
  await expect(page.getByLabel('Queued messages')).toContainText('Held in the original conversation');
  expect(posts).toBe(1);
});

for (const designer of [false, true]) test(`T05.32b ${designer ? 'designer stop and switch' : 'agent stop'} waits beyond acknowledgement for terminal truth`, async ({ page }, info) => {
  await shell(page);
  let terminal = false;
  let cancelled = 0;
  let selected = 'chat';
  const modeWrites: unknown[] = [];
  await page.route('**/api/workspaces/*/sessions/*/mode', route => {
    if (route.request().method() === 'PUT') { modeWrites.push(route.request().postDataJSON()); selected = 'work'; }
    return route.fulfill({ json: { session_id: `brain:${workspace}`, selected_mode: selected, updated_at: null } });
  });
  await page.route(designer ? '**/api/workspaces/*/brain/runs/active' : '**/api/workspaces/*/agent/runs/active', route =>
    route.fulfill({ json: { ...result, status: terminal ? 'cancelled' : 'running', unresolved_operations: terminal ? ['unresolved'] : [] } }));
  await page.route('**/api/runs/active/cancel', route => { cancelled++; return route.fulfill({ status: 202, json: { run_id: 'active' } }); });
  let response: ServerResponse | undefined;
  const server = createServer((_request, reply) => { response = reply; reply.writeHead(200, {
    'content-type': 'text/event-stream', 'access-control-allow-origin': 'http://127.0.0.1:5193' }); reply.write(': open\n\n'); });
  await new Promise<void>(resolve => server.listen(0, '127.0.0.1', resolve));
  await page.route('**/api/runs/*/events?*', route => route.continue({ url: `http://127.0.0.1:${(server.address() as {port: number}).port}/events` }));
  try {
    await page.goto(`/workspaces/${workspace}/${designer ? 'studio' : 'try'}?run=active`);
    await expect.poll(() => Boolean(response)).toBe(true);
    if (designer) {
      await page.getByRole('button', { name: 'Work', exact: true }).click();
      await expect(page.getByRole('button', { name: 'Chat', exact: true })).toHaveAttribute('aria-pressed', 'true');
      expect(modeWrites).toEqual([]);
      await page.getByRole('button', { name: 'Stop and switch', exact: true }).click();
    } else await page.getByRole('button', { name: 'Stop', exact: true }).click();
    await expect.poll(() => cancelled).toBe(1);
    await expect(page.getByRole('button', { name: 'Stopping', exact: true }).first()).toBeDisabled();
    if (designer) await page.screenshot({ path: info.outputPath('stopping.png'), fullPage: true });
    expect(modeWrites).toEqual([]);
    await expect(page.getByText('Stopped by you', { exact: true })).toHaveCount(0);
    terminal = true;
    response!.write(`id: 1\nevent: run.cancelled\ndata: ${JSON.stringify({ run_id: 'active', type: 'run.cancelled', seq: 1, payload: {} })}\n\n`);
    await expect(page.getByText('Stopped by you', { exact: true })).toBeVisible();
    if (designer) {
      await expect(page.getByRole('button', { name: 'Work', exact: true })).toHaveAttribute('aria-pressed', 'true');
      expect(modeWrites).toEqual([{ selected_mode: 'work' }]);
    }
    await expect(page.getByRole('button', { name: 'Stopping', exact: true })).toHaveCount(0);
  } finally { response?.destroy(); server.closeAllConnections(); await new Promise<void>(resolve => server.close(() => resolve())); }
});

for (const status of ['completed', 'running']) test(`the mode switch waits for the status of a turn that turns out to be ${status}`, async ({ page }) => {
  await shell(page);
  let selected = 'chat';
  const modeWrites: unknown[] = [];
  let release: (() => void) | undefined;
  const held = new Promise<void>(resolve => { release = resolve; });
  await page.route('**/api/workspaces/*/sessions/*/mode', route => {
    if (route.request().method() === 'PUT') { modeWrites.push(route.request().postDataJSON()); selected = 'work'; }
    return route.fulfill({ json: { session_id: `brain:${workspace}`, selected_mode: selected, updated_at: null } });
  });
  await page.route('**/api/workspaces/*/brain/runs/active', async route => {
    await held;
    await route.fulfill({ json: { ...result, status } });
  });
  await page.route('**/api/runs/*/events?*', route => route.abort());
  await page.goto(`/workspaces/${workspace}/studio?run=active`);
  const modes = page.getByRole('group', { name: 'Mode for the next run' });
  const work = modes.getByRole('button', { name: 'Work', exact: true });
  await expect(modes.getByRole('button', { name: 'Chat', exact: true })).toHaveAttribute('aria-pressed', 'true');
  try {
    // Nothing is known of the turn yet: no switch and nobody is asked to stop it. A short wait says nothing; one that lasts says why.
    await expect(work).toBeDisabled();
    expect(await modes.getByRole('status').count()).toBe(0);
    await expect(modes.getByRole('status')).toHaveText("You can switch once the current run's status is known.");
    await work.click({ force: true });
    await expect(page.getByRole('button', { name: 'Stop and switch', exact: true })).toHaveCount(0);
    expect(modeWrites).toEqual([]);
    release!();
    await expect(work).toBeEnabled();
    await expect(modes.getByRole('status')).toHaveCount(0);
    await work.click();
    if (status === 'running') {
      await expect(page.getByRole('button', { name: 'Stop and switch', exact: true })).toBeVisible();
      expect(modeWrites).toEqual([]);
    } else {
      await expect(work).toHaveAttribute('aria-pressed', 'true');
      await expect(page.getByRole('button', { name: 'Stop and switch', exact: true })).toHaveCount(0);
      expect(modeWrites).toEqual([{ selected_mode: 'work' }]);
    }
  } finally { release!(); }
});

test('the mode switch waits without a line while the status of a turn just sent is read', async ({ page }) => {
  await shell(page);
  let release: (() => void) | undefined;
  await page.route('**/api/workspaces/*/brain/runs/active', route => route.fulfill({ json: { ...result, status: 'completed' } }));
  await page.route('**/api/sessions/*/runs', route => route.fulfill({ status: 202, json: { run_id: 'next' } }));
  await page.route('**/api/workspaces/*/brain/runs/next', async route => {
    await new Promise<void>(resolve => { release = resolve; });
    await route.fulfill({ json: { ...result, run_id: 'next', status: 'completed' } });
  });
  await page.route('**/api/runs/*/events?*', route => route.abort());
  await page.goto(`/workspaces/${workspace}/studio`);
  const modes = page.getByRole('group', { name: 'Mode for the next run' });
  const work = modes.getByRole('button', { name: 'Work', exact: true });
  const line = modes.getByText("You can switch once the current run's status is known.", { exact: true });
  await expect(work).toBeEnabled();
  const box = page.getByRole('textbox', { name: 'Message Brain' });
  await box.fill('A normal message'); await box.press('Enter');
  await expect.poll(() => Boolean(release)).toBe(true);
  await expect(work).toBeDisabled();
  let drawn = await line.count();
  release!();
  await expect.poll(async () => { drawn += await line.count(); return work.isEnabled(); }).toBe(true);
  expect(drawn).toBe(0);
});

for (const failed of ['turn', 'conversation']) test(`the mode switch says at once why it waits when the ${failed} cannot be read`, async ({ page }) => {
  await shell(page);
  const refused = { status: 503, json: { error: 'Not available.' } };
  await page.route(failed === 'turn' ? '**/api/workspaces/*/brain/runs/active' : '**/api/workspaces/*/brain/transcript',
    route => route.fulfill(refused));
  await page.route('**/api/runs/*/events?*', route => route.abort());
  await page.goto(`/workspaces/${workspace}/studio`);
  const modes = page.getByRole('group', { name: 'Mode for the next run' });
  await expect(page.getByText(failed === 'turn' ? 'Brain turn unavailable' : 'Design conversation unavailable', { exact: true })).toBeVisible();
  // Sooner than the delay of a wait that is only slow.
  await expect(modes.getByText("You can switch once the current run's status is known.", { exact: true })).toBeVisible({ timeout: 500 });
  await expect(modes.getByRole('button', { name: 'Work', exact: true })).toBeDisabled();
});

test('T05.32 a mode-switch proposal is disposed when the canonical conversation changes', async ({ page }) => {
  await shell(page);
  let session = `brain:${workspace}`;
  const writes: string[] = [];
  await page.route('**/api/workspaces/*/brain/transcript', route => route.fulfill({ json: {
    session_id: session, latest_run_id: 'active', messages: [],
  } }));
  await page.route('**/api/workspaces/*/sessions/*/mode', route => {
    if (route.request().method() !== 'GET') writes.push(route.request().url());
    return route.fulfill({ json: { session_id: session, selected_mode: 'chat', updated_at: null } });
  });
  await page.route('**/api/runs/*/events?*', route => route.abort());
  await page.goto(`/workspaces/${workspace}/studio?run=active`);
  await page.getByRole('button', { name: 'Work', exact: true }).click();
  await expect(page.getByRole('button', { name: 'Stop and switch', exact: true })).toBeVisible();
  session = `session_${'d'.repeat(32)}`;
  const fresh = page.waitForResponse(response => response.url().includes(`/sessions/${session}/mode`));
  await page.evaluate(() => { window.dispatchEvent(new Event('offline')); window.dispatchEvent(new Event('online')); });
  await fresh;
  await expect(page.getByRole('button', { name: 'Stop and switch', exact: true })).toHaveCount(0);
  const box = page.getByRole('textbox', { name: 'Message Brain' });
  await box.fill('Queue in the current conversation'); await box.press('Enter');
  await expect(page.getByLabel('Queued messages')).toContainText('Queue in the current conversation');
  expect(writes).toEqual([]);
});

test('a reload while a Try message is being sent sends it again with the same request key, and follows the one run', async ({ page }) => {
  await shell(page);
  const posts: Record<string, unknown>[] = [];
  let wake: (() => void) | undefined;
  await page.route('**/api/workspaces/*/agent/runs', async route => {
    posts.push(route.request().postDataJSON());
    // The first send reaches the host, and its answer is held until the page has reloaded: it then has nowhere to go.
    if (posts.length === 1) { await new Promise<void>(resolve => { wake = resolve; }); return route.fulfill({ status: 202, json: { run_id: 'next' } }).catch(() => undefined); }
    return route.fulfill({ status: 202, json: { run_id: 'next' } });
  });
  await page.route('**/api/workspaces/*/agent/runs/*', route => route.fulfill({ json: { ...result, run_id: 'next', status: 'completed', output: 'The one answer' } }));
  await page.goto(`/workspaces/${workspace}/try`);
  const box = page.getByRole('textbox', { name: 'Message your agent' });
  await expect(page.getByRole('button', { name: 'Attach files', exact: true })).toBeEnabled();
  await box.fill('Keep this exact message'); await box.press('Enter');
  await expect.poll(() => posts.length).toBe(1);
  await page.reload();
  await expect.poll(() => posts.length, 'sent again once after the reload').toBe(2);
  expect(posts[1], 'the same body and the same request key').toEqual(posts[0]);
  await expect(page).toHaveURL(/run=next/);
  await expect(page.getByText('The one answer')).toBeVisible();
  await expect(box).toHaveValue('');
  // Answered: a later reload sends nothing.
  await page.reload();
  await expect(page.getByText('The one answer')).toBeVisible();
  expect(posts).toHaveLength(2);
  wake?.();
});

// A run the PLATFORM started in the designer's session (the autopilot window's wake after a self-test) holds the session like any run.
// The page opened before it began, so it believes the conversation is idle: the person types and sends, the host answers 409
// `session_busy`. The person's message is kept and goes exactly once when the run ends, and the page says why it waits.
const WAIT_TEXT = {
  en: 'The Brain is reading the test results. A message you send now waits and goes out once, when it finishes.',
  fa: 'مغز در حال خواندن نتیجهٔ خودآزمایی است. پیامی که اکنون می‌فرستید منتظر می‌ماند و پس از پایان کار، یک بار ارسال می‌شود.',
} as const;
const NOT_CONFIRMED = { en: 'Your message was not confirmed', fa: 'پیام شما تأیید نشد' } as const;
for (const language of ['en', 'fa'] as const) test(`a message sent while the platform's own run holds the designer waits and goes once (${language})`, async ({ page }, info) => {
  await shell(page);
  if (language === 'fa') await page.addInitScript(() => localStorage.setItem('agentogami_studio_language', 'fa'));
  let wakeStarted = false;
  let wakeDone = false;
  const posts: { input: string; request_key: string }[] = [];
  await page.route('**/api/workspaces/*/brain/transcript', route => route.fulfill({ json: {
    session_id: `brain:${workspace}`, latest_run_id: wakeStarted ? 'wake' : 'done',
    messages: [{ role: 'assistant', parts: [{ kind: 'text', text: 'I started the self-test.', id: 'done:0:0' }] },
      ...(wakeStarted ? [{ role: 'user', parts: [{ kind: 'event', event: 'autopilot_wake', id: 'wake:1:0' }] }] : [])],
  } }));
  await page.route('**/api/sessions/**/runs', route => {
    posts.push(route.request().postDataJSON());
    wakeStarted = true;   // the platform's run was admitted before this request reached the host
    return posts.length === 1 ? route.fulfill({ status: 409, json: { kind: 'session_busy', active_run_id: 'wake', status: 'running' } })
      : route.fulfill({ status: 202, json: { run_id: 'next' } });
  });
  await page.route('**/api/workspaces/*/brain/runs/*', route => {
    const id = new URL(route.request().url()).pathname.split('/').at(-1);
    return route.fulfill({ json: { ...result, run_id: id, status: id === 'done' || (id === 'wake' && wakeDone) ? 'completed' : 'running' } });
  });
  const responses = new Map<string, ServerResponse>();
  const server = createServer((request, reply) => { responses.set(request.url!.slice(1), reply); reply.writeHead(200, {
    'content-type': 'text/event-stream', 'access-control-allow-origin': 'http://127.0.0.1:5193' }); reply.write(': open\n\n'); });
  await new Promise<void>(resolve => server.listen(0, '127.0.0.1', resolve));
  await page.route('**/api/runs/*/events?*', route => route.continue({ url: `http://127.0.0.1:${(server.address() as {port: number}).port}/${new URL(route.request().url()).pathname.split('/').at(-2)}` }));
  try {
    await page.goto(`/workspaces/${workspace}/studio`);
    const box = page.getByRole('textbox', { name: language === 'fa' ? /.+/ : 'Message Brain' });
    await expect(box).toBeVisible();
    await expect(page.getByText('I started the self-test.', { exact: true })).toBeVisible();   // the conversation is read: the page believes it is idle
    await box.fill('Please also add a refund rule'); await box.press('Enter');
    await expect.poll(() => responses.has('wake')).toBe(true);   // the page followed the platform's run
    await expect(page.getByLabel('Queued messages')).toContainText('Please also add a refund rule');
    await expect(page.getByText(WAIT_TEXT[language], { exact: true })).toBeVisible();
    await expect(page.getByRole('heading', { name: NOT_CONFIRMED[language] })).toHaveCount(0);   // no "your message was not confirmed" error
    expect(posts).toHaveLength(1);
    if (process.env.SHOT_DIR) for (const width of [1280, 390] as const) {
      if (language === 'fa' && width === 390) continue;
      await page.setViewportSize({ width, height: width === 390 ? 844 : 720 });
      await page.waitForTimeout(300);
      await page.screenshot({ path: `${process.env.SHOT_DIR}/after-${language}-${width}.png` });
    }
    wakeDone = true;
    responses.get('wake')!.write(`id: 1\nevent: run.completed\ndata: ${JSON.stringify({ run_id: 'wake', type: 'run.completed', seq: 1, payload: {} })}\n\n`);
    await expect.poll(() => posts.length).toBe(2);
    expect(posts[1]).toEqual(posts[0]);   // the same message under the same request key: one message, never a second copy
    expect(posts[0]).toMatchObject({ input: 'Please also add a refund rule', request_key: expect.any(String) });
    await expect(page.getByLabel('Queued messages')).toHaveCount(0);
    await expect(page.getByText(WAIT_TEXT[language], { exact: true })).toHaveCount(0);
    await expect(page.getByRole('heading', { name: NOT_CONFIRMED[language] })).toHaveCount(0);
    await page.waitForTimeout(500);
    expect(posts).toHaveLength(2);
  } finally { for (const response of responses.values()) response.destroy(); server.closeAllConnections(); await new Promise<void>(resolve => server.close(() => resolve())); }
});

// Back to a conversation whose address still names the person's own turn: the page then follows the platform's newer turn, which ended long
// ago. For a moment it said that this turn was still at work and that a message would wait, by the state of the turn it had just left.
test('back in the conversation, an ended turn of the platform is never said to be running', async ({ page }) => {
  await shell(page);
  await page.addInitScript(() => {
    const seen: string[] = []; (window as unknown as { seen: string[] }).seen = seen;
    new MutationObserver(() => { const wait = document.querySelector('.studio-wait'); if (wait) seen.push(wait.textContent ?? ''); })
      .observe(document, { subtree: true, childList: true });
  });
  await page.route('**/api/workspaces/*/brain/transcript', route => route.fulfill({ json: { session_id: `brain:${workspace}`, latest_run_id: 'wake', messages: [
    { role: 'user', parts: [{ kind: 'text', text: 'Build it', id: 'mine:0:0' }] }, { role: 'assistant', parts: [{ kind: 'text', text: 'It is built.', id: 'mine:1:0' }] },
    { role: 'user', parts: [{ kind: 'event', event: 'self_test_report', id: 'wake:0:0' }] }, { role: 'assistant', parts: [{ kind: 'text', text: 'Your self-test passed.', id: 'wake:1:0' }] }] } }));
  const read: string[] = [];
  await page.route('**/api/workspaces/*/brain/runs/*', async route => {
    const id = new URL(route.request().url()).pathname.split('/').at(-1)!;
    if (id === 'wake') await new Promise(resolve => setTimeout(resolve, 300));
    await route.fulfill({ json: { ...result, run_id: id, status: 'completed', output: id === 'wake' ? 'Your self-test passed.' : 'It is built.' } });
    read.push(id);
  });
  await page.goto(`/workspaces/${workspace}/studio?run=mine`);
  await expect.poll(() => read.includes('wake')).toBe(true);   // the platform's turn took the place of the one the address names
  await expect(page.getByText('Your self-test passed.')).toBeVisible();
  await page.waitForTimeout(300);
  expect(await page.evaluate(() => (window as unknown as { seen: string[] }).seen)).toEqual([]);
});
