import { viewAs } from './view-as';
import { expect, test, type Page } from '@playwright/test';
import { createServer, type ServerResponse } from 'node:http';
import { extraWorkspaceJson, isPageChoice, NO_SITE_MAP } from './api-fixtures';

const workspace = 'ws_123456789abc';
const result = { run_id: 'brain-turn', status: 'completed', output: 'Your saved design answer.', partial: null,
  limit_reason: null, verification_status: 'not_requested', pending_approvals: [], unresolved_operations: [],
  usage: { settled: { amount: 80, currency: 'USD' }, held: { amount: 0, currency: 'USD' } } };

async function shell(page: Page) {
  await page.route('**/api/inbox', route => route.fulfill({ json: { count: 0, approvals: [], questions: [] } }));
  await page.route('**/v1/**', route => route.fulfill({ json: {
    pending: [], agents: [], workspaces: [], messages: [], choices: [], cost_usd: 0, turns: 0,
  } }));
  await page.route('**/api/workspaces/**', route => {
    const path = new URL(route.request().url()).pathname;
    if (isPageChoice(path)) return route.fulfill(NO_SITE_MAP);
    const extra = extraWorkspaceJson(path, workspace);
    if (extra !== undefined) return route.fulfill({ json: extra });
    if (path.endsWith('/files/design/proposed-spec.json')) return route.fulfill({ status: 404, json: { error: 'No saved proposal' } });
    return route.fulfill({ json: path.endsWith('/brain/transcript') ? { session_id: `brain:${workspace}`, latest_run_id: null, messages: [] }
      : path.endsWith('/spec/current') ? { version: null, resolved: null }
      : path.endsWith('/composition') ? { report: { ok: false, refusals: [], composition: null, validation: null } }
      : path.endsWith('/mode') ? { session_id: `brain:${workspace}`, selected_mode: 'chat', updated_at: null }
      : path.includes('/brain/runs/') ? result : { workspace_id: workspace } });
  });
}

// Reuse native-console.spec.ts's real browser EventSource / loopback SSE seam.
async function stream(page: Page) {
  const connections: { url: URL; response: ServerResponse }[] = [];
  const server = createServer((request, response) => {
    response.writeHead(200, { 'content-type': 'text/event-stream', 'cache-control': 'no-cache',
      'access-control-allow-origin': 'http://127.0.0.1:5189' });
    response.write(': open\n\n');
    connections.push({ url: new URL(request.url!, 'http://fixture'), response });
  });
  await new Promise<void>(resolve => server.listen(0, '127.0.0.1', resolve));
  const address = server.address() as { port: number };
  await page.route('**/api/runs/*/events?*', route => {
    const original = new URL(route.request().url());
    return route.continue({ url: `http://127.0.0.1:${address.port}${original.pathname}${original.search}` });
  });
  return { connections,
    async connected(count: number) { await expect.poll(() => connections.length).toBe(count); },
    emit(type: string, data: unknown, seq?: number) {
      const runId = connections.at(-1)!.url.pathname.split('/')[3];
      const body = seq === undefined ? data : { schema_version: 1, event_id: `event-${seq}`, seq, type, run_id: runId, payload: data };
      connections.at(-1)!.response.write(`${seq === undefined ? '' : `id: ${seq}\n`}event: ${type}\ndata: ${JSON.stringify(body)}\n\n`);
    },
    drop() { connections.at(-1)!.response.end(); },
    async close() { for (const item of connections) item.response.destroy(); await new Promise<void>(resolve => server.close(() => resolve())); },
  };
}

test('T05.16 a designer turn uses one native request and no legacy execution', async ({ page }) => {
  await shell(page);
  const posts: { path: string; body: Record<string, unknown> }[] = [];
  const legacy: string[] = [];
  page.on('request', request => { if (request.method() === 'POST' && request.url().includes('/v1/workspaces/')) legacy.push(request.url()); });
  await page.route('**/api/sessions/**/runs', route => {
    posts.push({ path: new URL(route.request().url()).pathname, body: route.request().postDataJSON() });
    return route.fulfill({ status: 202, json: { run_id: 'brain-turn' } });
  });
  await page.goto(`/workspaces/${workspace}/studio`);
  await page.getByRole('textbox', { name: 'Message Brain' }).fill('Design a support assistant.');
  await page.getByRole('button', { name: 'Send', exact: true }).dblclick();
  await expect.poll(() => posts.length).toBe(1);
  expect(decodeURIComponent(posts[0].path)).toBe(`/api/sessions/brain:${workspace}/runs`);
  expect(posts[0].body).toEqual({ input: 'Design a support assistant.', request_key: expect.any(String) });
  expect(legacy).toEqual([]);
  await expect(page).toHaveURL(/agent\/design\?brain_run=brain-turn/);
  await expect(page.getByText('Your saved design answer.', { exact: true })).toBeVisible();
});

test('T05.16 queues until canonical terminal state, follows the cursor, and offers Stop', async ({ page }) => {
  await shell(page);
  const posts: Record<string, unknown>[] = [];
  let ended = false;
  let stopped = false;
  let modeAvailable = true;
  let releaseRead: (() => void) | undefined;
  await page.route('**/api/workspaces/*/sessions/*/mode', route => route.fulfill(modeAvailable ? { json: {
    session_id: `brain:${workspace}`, selected_mode: 'chat', updated_at: null,
  } } : { status: 404, json: { error: 'unknown workspace' } }));
  await page.route('**/api/sessions/**/runs', route => {
    posts.push(route.request().postDataJSON());
    return route.fulfill({ status: 202, json: { run_id: posts.length === 1 ? 'brain-turn' : 'queued-turn' } });
  });
  await page.route('**/api/workspaces/*/brain/runs/*', async route => {
    const id = new URL(route.request().url()).pathname.split('/').at(-1);
    if (ended && id === 'brain-turn') await new Promise<void>(resolve => { releaseRead = resolve; });
    return route.fulfill({ json: { ...result, run_id: id, status: id === 'brain-turn' && ended ? 'completed' : stopped ? 'cancelled' : 'running', output: null } });
  });
  await page.route('**/api/runs/queued-turn/cancel', route => {
    stopped = true;
    return route.fulfill({ status: 202, json: { run_id: 'queued-turn' } });
  });
  const events = await stream(page);
  try {
    await page.goto(`/workspaces/${workspace}/studio`);
    const box = page.getByRole('textbox', { name: 'Message Brain' });
    await box.fill('First design request');
    await page.getByRole('button', { name: 'Send', exact: true }).click();
    await events.connected(1);
    events.emit('run.claimed', {}, 9);
    events.emit('delta', { kind: 'text', index: 0, text: 'Live designer preview' });
    await expect(page.getByText('Live designer preview', { exact: true })).toBeVisible();
    events.drop();
    await events.connected(2);
    expect(events.connections[1].url.searchParams.get('after_seq')).toBe('9');
    await box.fill('Then add email support');
    await expect(page.getByRole('button', { name: 'Send', exact: true })).toBeEnabled();
    await box.press('Enter');
    await expect(page.getByText('Queued message', { exact: true })).toBeVisible();
    expect(posts).toHaveLength(1);
    modeAvailable = false;
    // TanStack's ordinary network-reconnect refetch must not leave stale mode data
    // sufficient for a later queue drain after the canonical read fails.
    await page.evaluate(() => {
      window.dispatchEvent(new Event('offline'));
      window.dispatchEvent(new Event('online'));
    });
    await expect(page.getByRole('button', { name: 'Try again', exact: true })).toBeVisible();
    ended = true;
    events.emit('run.completed', {}, 10);
    await expect.poll(() => Boolean(releaseRead)).toBe(true);
    expect(posts).toHaveLength(1); // terminal stream alone cannot drain the queue
    releaseRead!();
    await expect(page.getByText('Saved', { exact: true })).toBeVisible();
    await expect(page.getByText('Queued message', { exact: true })).toBeVisible();
    expect(posts).toHaveLength(1); // terminal GET still needs a readable mode
    modeAvailable = true;
    await page.getByRole('button', { name: 'Try again', exact: true }).click();
    await expect.poll(() => posts.length).toBe(2);
    expect(posts[1]).toEqual({ input: 'Then add email support', request_key: expect.any(String) });
    expect(posts[1].request_key).not.toBe(posts[0].request_key);
    await events.connected(3);
    await page.getByRole('button', { name: 'Stop', exact: true }).click();
    await expect(page.getByText('Stopped by you', { exact: true })).toBeVisible();
    expect(posts).toHaveLength(2);
  } finally { releaseRead?.(); await events.close(); }
});

test('T05.16b reload reads canonical history and the saved proposal without replaying a turn', async ({ page }) => {
  await viewAs(page, 'advanced');   // the saved proposal is on the right-hand panel, Advanced's since slice 3
  await shell(page);
  const posts: string[] = [];
  page.on('request', request => { if (request.method() === 'POST') posts.push(request.url()); });
  await page.route('**/api/workspaces/*/brain/transcript', route => route.fulfill({ json: {
    session_id: `brain:${workspace}`, latest_run_id: 'brain-turn', messages: [
      { role: 'user', parts: [{ kind: 'text', text: 'Saved customer request', id: 'brain-turn:0:0' }] },
      { role: 'assistant', parts: [{ kind: 'text', text: result.output, id: 'brain-turn:1:0' },
        { kind: 'tool', args: { secret: 'private-tool-args' }, id: 'brain-turn:1:1' }] },
    ],
  } }));
  await page.route('**/api/workspaces/*/files/design/proposed-spec.json*', route => route.fulfill({ json: {
    path: 'design/proposed-spec.json', content: JSON.stringify({ v: 1, toggles: {}, system_prompt: 'Answer from approved help pages.' }),
  } }));
  await page.goto(`/workspaces/${workspace}/studio`);
  await expect(page.getByText('Answer from approved help pages.', { exact: true })).toBeVisible();
  await page.reload();
  await expect(page.getByText('Saved customer request', { exact: true })).toBeVisible();
  await expect(page.getByText(result.output, { exact: true })).toHaveCount(1);
  await expect(page.getByText('Answer from approved help pages.', { exact: true })).toBeVisible();
  await expect(page.getByRole('button', { name: /Confirm.*build my agent/ })).toHaveCount(0);
  await expect(page.getByText(/private-tool-args|brain-turn|ws_123456789abc/)).toHaveCount(0);
  expect(posts).toEqual([]);
});

test('T05.16 designer build uses the shared native approval card and exact canonical IDs', async ({ page }) => {
  await shell(page);
  let decided = false;
  let releaseAck: (() => void) | undefined;
  const writes: unknown[] = [];
  const pending = { approval_id: 'build-approval', op_id: 'private-operation', digest: '1'.repeat(64),
    tool_version: '1', requested_by: 'private-requester', reviewers: { roles: ['client'], count: 1 },
    decided_by: null, policy_revision: 2, expires_at: new Date(Date.now() + 60_000).toISOString(),
    revision: 3, status: 'pending', run_id: 'brain-turn', tool: 'brain.build_agent', description: 'Build your agent',
    args: { private_argument: 'never-render' }, resource_key: 'private-resource', allow_for_session: false };
  await page.route('**/api/workspaces/*/brain/runs/brain-turn', route => route.fulfill({ json: decided ? result : {
    ...result, status: 'waiting_approval', output: null, pending_approvals: ['build-approval'],
  } }));
  await page.route('**/api/approvals**', async route => {
    if (route.request().method() === 'GET') return route.fulfill({ json: decided ? [] : [pending,
      { ...pending, approval_id: 'unrelated', description: 'Unrelated action' }] });
    writes.push(route.request().postDataJSON()); decided = true;
    await new Promise<void>(resolve => { releaseAck = resolve; });
    return route.fulfill({ json: { ...pending, status: 'approved', revision: 4 } });
  });
  const events = await stream(page);
  try {
    await page.goto(`/workspaces/${workspace}/studio?run=brain-turn`);
    await expect(page.getByRole('button', { name: 'Approve and build', exact: true })).toBeVisible();
    await expect(page.getByText('Unrelated action', { exact: true })).toHaveCount(0);
    await page.getByRole('button', { name: 'Approve and build', exact: true }).click();
    await expect.poll(() => Boolean(releaseAck)).toBe(true);
    await events.connected(1);
    events.emit('approval.decided', {}, 11);
    await expect(page.getByText('Saved', { exact: true })).toBeVisible();
    await expect(page.getByRole('button', { name: 'Approve and build', exact: true })).toHaveCount(0);
    await expect(page.getByText('You approved building your agent.', { exact: true })).toHaveCount(0);
    releaseAck!();
    await expect(page.getByText('You approved building your agent.', { exact: true })).toHaveCount(1);
    expect(writes).toEqual([{ decision: 'approve', revision: 3 }]);
    await expect(page.getByText(/never-render|private-operation|build-approval/)).toHaveCount(0);
  } finally { releaseAck?.(); await events.close(); }
});

// A message typed while a card waits is held until the card is answered. "Queued message" alone left the person waiting for a reply
// that could not come, so the page says what it waits for, and says it no longer once the card is answered.
test('T05.16f a message typed while a build card waits says it is read after the card is answered, then goes', async ({ page }) => {
  await shell(page);
  let decided = false;
  const sent: string[] = [];
  const pending = { approval_id: 'build-approval', op_id: 'private-operation', digest: '1'.repeat(64),
    tool_version: '1', requested_by: 'private-requester', reviewers: { roles: ['client'], count: 1 },
    decided_by: null, policy_revision: 2, expires_at: new Date(Date.now() + 60_000).toISOString(),
    revision: 3, status: 'pending', run_id: 'brain-turn', tool: 'brain.build_agent', description: 'Build your agent',
    args: {}, resource_key: 'private-resource', allow_for_session: false };
  await page.route('**/api/workspaces/*/brain/runs/brain-turn', route => route.fulfill({ json: decided ? result : {
    ...result, status: 'waiting_approval', output: null, pending_approvals: ['build-approval'],
  } }));
  await page.route('**/api/approvals**', async route => {
    if (route.request().method() === 'GET') return route.fulfill({ json: decided ? [] : [pending] });
    decided = true;
    return route.fulfill({ json: { ...pending, status: 'denied', revision: 4 } });
  });
  await page.route('**/api/sessions/**/runs', route => {
    sent.push(route.request().postDataJSON().input);
    return route.fulfill({ status: 202, json: { run_id: 'next-turn', session_id: `brain:${workspace}` } });
  });
  const events = await stream(page);
  try {
    await page.goto(`/workspaces/${workspace}/studio?run=brain-turn`);
    await expect(page.getByRole('button', { name: 'Approve and build', exact: true })).toBeVisible();
    await page.getByRole('textbox', { name: 'Message Brain' }).fill('Please try the draft once first');
    await page.keyboard.press('Enter');
    const queue = page.getByRole('list', { name: 'Queued messages' });
    await expect(queue).toContainText('Please try the draft once first');
    await expect(queue).toContainText('The Brain reads this after you answer the card.');
    expect(sent).toEqual([]);
    await page.getByRole('button', { name: 'Deny', exact: true }).click();
    await events.connected(1);
    events.emit('approval.decided', {}, 11);
    await expect.poll(() => sent).toEqual(['Please try the draft once first']);
    await expect(page.getByText('The Brain reads this after you answer the card.')).toHaveCount(0);
  } finally { await events.close(); }
});

// P59 beside 05.14 and D12: once the history records the decided build card, the decision is said once. The live acknowledged
// line stays (it holds keyboard focus); the record keeps its facts without the sentence until a reload, when it says it again.
test('T05.16c an acknowledged build decision is said once when the history already records it', async ({ page }) => {
  await shell(page);
  let decided = false;
  const pending = { approval_id: 'build-approval', op_id: 'private-operation', digest: '1'.repeat(64),
    tool_version: '1', requested_by: 'private-requester', reviewers: { roles: ['client'], count: 1 },
    decided_by: null, policy_revision: 2, expires_at: new Date(Date.now() + 60_000).toISOString(),
    revision: 3, status: 'pending', run_id: 'brain-turn', tool: 'brain.build_agent', description: 'Build your agent',
    args: {}, resource_key: 'private-resource', allow_for_session: false };
  await page.route('**/api/workspaces/*/brain/runs/brain-turn', route => route.fulfill({ json: decided ? result : {
    ...result, status: 'waiting_approval', output: null, pending_approvals: ['build-approval'],
  } }));
  await page.route('**/api/workspaces/*/brain/transcript', route => route.fulfill({ json: { session_id: `brain:${workspace}`,
    latest_run_id: 'brain-turn', messages: decided ? [{ role: 'assistant', parts: [{ kind: 'build', id: 'brain-turn:1:0:build',
      decision: 'approved', purpose: 'Answer order questions', knowledge_sources: [], connections: [], decided_at: new Date().toISOString() }] }] : [] } }));
  await page.route('**/api/approvals**', async route => {
    if (route.request().method() === 'GET') return route.fulfill({ json: decided ? [] : [pending] });
    decided = true;
    return route.fulfill({ json: { ...pending, status: 'approved', revision: 4 } });
  });
  const events = await stream(page);
  try {
    await page.goto(`/workspaces/${workspace}/studio?run=brain-turn`);
    await page.getByRole('button', { name: 'Approve and build', exact: true }).focus();
    await page.keyboard.press('Enter');
    const record = page.locator('.build-card-record');
    await expect(record).toHaveCount(1);
    await expect(record).toContainText('Answer order questions');
    await expect(record).not.toContainText('You approved building your agent.');
    const line = page.getByRole('status').filter({ hasText: /^You approved building your agent\.$/ });
    await expect(line).toHaveCount(1);
    await expect(line).toBeFocused();                                                    // D12: focus is not dropped to the page
    await expect(page.getByText('You approved building your agent.', { exact: true })).toHaveCount(1);
    // Another run, then Back (client-side, no reload): the live turn mounts afresh with no line, so the record says it again.
    await page.evaluate(() => { history.pushState(null, '', `${location.pathname}?run=other-turn`); dispatchEvent(new PopStateEvent('popstate')); });
    await expect(record).toContainText('You approved building your agent.');
    await page.goBack();
    await expect(page).toHaveURL(/run=brain-turn/);
    await expect(record).toContainText('You approved building your agent.');
    await expect(page.getByText('You approved building your agent.', { exact: true })).toHaveCount(1);
    await page.reload();
    await expect(record).toContainText('You approved building your agent.');            // nothing acknowledged in this page now
    await expect(page.getByText('You approved building your agent.', { exact: true })).toHaveCount(1);
  } finally { await events.close(); }
});

// The line said only that changes were requested, never which: the person's own words were nowhere in the chat.
test('the words of a change request on the build card are in the conversation, once, also after a reload', async ({ page }) => {
  await shell(page);
  const words = 'Say that we accept card payments only.';
  let decided = false, saved = false;
  const pending = { approval_id: 'build-approval-3', op_id: 'private-operation', digest: '3'.repeat(64),
    tool_version: '1', requested_by: 'private-requester', reviewers: { roles: ['client'], count: 1 },
    decided_by: null, policy_revision: 2, expires_at: new Date(Date.now() + 60_000).toISOString(),
    revision: 3, status: 'pending', run_id: 'brain-turn', tool: 'brain.build_agent', description: 'Build your agent',
    args: {}, resource_key: 'private-resource', allow_for_session: false };
  await page.route('**/api/workspaces/*/brain/runs/brain-turn', route => route.fulfill({ json: saved ? result : {
    ...result, status: decided ? 'running' : 'waiting_approval', output: null, pending_approvals: decided ? [] : ['build-approval-3'],
  } }));
  await page.route('**/api/workspaces/*/brain/transcript', route => route.fulfill({ json: { session_id: `brain:${workspace}`,
    latest_run_id: 'brain-turn', messages: saved ? [{ role: 'user', parts: [{ kind: 'text', id: 'brain-turn:2:1', text: words }] }] : [] } }));
  await page.route('**/api/approvals**', async route => {
    if (route.request().method() === 'GET') return route.fulfill({ json: decided ? [] : [pending] });
    decided = true;
    return route.fulfill({ json: { ...pending, status: 'superseded', revision: 4 } });
  });
  const events = await stream(page);
  try {
    await page.goto(`/workspaces/${workspace}/studio?run=brain-turn`);
    await page.getByRole('button', { name: 'Request changes', exact: true }).click();
    await page.getByRole('textbox', { name: 'Requested changes', exact: true }).fill(words);
    await page.getByRole('button', { name: 'Send change request', exact: true }).click();
    const line = page.getByRole('status').filter({ hasText: 'You requested changes to building your agent.' });
    await expect(line).toContainText(words);
    saved = true;                                             // the Brain goes on; the saved conversation holds their message
    events.emit('run.completed', {}, 9);
    await expect(page.getByLabel('Your message')).toContainText(words);
    await expect(line).not.toContainText(words);
    await expect(page.getByText(words, { exact: true })).toHaveCount(1);
    await page.reload();
    await expect(page.getByLabel('Your message')).toContainText(words);
    await expect(page.getByText(words, { exact: true })).toHaveCount(1);
  } finally { await events.close(); }
});

// A record the history already held when the page read it cannot be the decision this page goes on to make: it keeps its sentence
// beside the new decision's live line, even while the new decision's own record has not arrived (or never does).
test('T05.16d an earlier decided build card keeps its sentence beside a new decision of the same kind', async ({ page }) => {
  await shell(page);
  let decided = false;
  const pending = { approval_id: 'build-approval-2', op_id: 'private-operation', digest: '2'.repeat(64),
    tool_version: '1', requested_by: 'private-requester', reviewers: { roles: ['client'], count: 1 },
    decided_by: null, policy_revision: 2, expires_at: new Date(Date.now() + 60_000).toISOString(),
    revision: 3, status: 'pending', run_id: 'brain-turn', tool: 'brain.build_agent', description: 'Build your agent',
    args: {}, resource_key: 'private-resource', allow_for_session: false };
  await page.route('**/api/workspaces/*/brain/runs/brain-turn', route => route.fulfill({ json: decided ? result : {
    ...result, status: 'waiting_approval', output: null, pending_approvals: ['build-approval-2'],
  } }));
  await page.route('**/api/workspaces/*/brain/transcript', route => route.fulfill({ json: { session_id: `brain:${workspace}`,
    latest_run_id: 'brain-turn', messages: [{ role: 'assistant', parts: [{ kind: 'build', id: 'brain-turn:1:0:build',
      decision: 'declined', purpose: 'First try', knowledge_sources: [], connections: [], decided_at: new Date().toISOString() }] }] } }));
  await page.route('**/api/approvals**', async route => {
    if (route.request().method() === 'GET') return route.fulfill({ json: decided ? [] : [pending] });
    decided = true;
    return route.fulfill({ json: { ...pending, status: 'denied', revision: 4 } });
  });
  const events = await stream(page);
  try {
    await page.goto(`/workspaces/${workspace}/studio?run=brain-turn`);
    await expect(page.locator('.build-card-record')).toContainText('You denied building your agent.');
    await page.getByRole('button', { name: 'Deny', exact: true }).click();
    await expect(page.getByRole('status').filter({ hasText: /^You denied building your agent\.$/ })).toHaveCount(1);
    await expect(page.locator('.build-card-record')).toContainText('You denied building your agent.');
    await expect(page.getByText('You denied building your agent.', { exact: true })).toHaveCount(2);
  } finally { await events.close(); }
});

test('T05.16 designer questions reuse the typed terminal reply and source mode', async ({ page }) => {
  await shell(page);
  const output = { questions: [{ question: 'Which inbox?', choices: ['Support', 'Sales'], multi_select: false }] };
  const writes: unknown[] = [];
  await page.route('**/api/workspaces/*/brain/runs/brain-turn', route => route.fulfill({ json: { ...result, output } }));
  await page.route('**/api/runs/brain-turn', route => route.fulfill({ json: { ...result, output } }));
  await page.route('**/api/runs/brain-turn/question-context', route => route.fulfill({ json: {
    run_id: 'brain-turn', session_id: `brain:${workspace}`, mode: 'chat', output, answerable: true, continuation_run_id: null,
  } }));
  await page.route('**/api/workspaces/*/brain/runs/answer-turn', route => route.fulfill({ json: { ...result, run_id: 'answer-turn' } }));
  await page.route('**/api/sessions/**/runs', route => {
    writes.push(route.request().postDataJSON());
    return route.fulfill({ status: 202, json: { run_id: 'answer-turn' } });
  });
  await page.goto(`/workspaces/${workspace}/studio?run=brain-turn`);
  await page.getByRole('button', { name: 'Support (Recommended)', exact: true }).click();
  await expect.poll(() => writes.length).toBe(1);
  expect(writes).toEqual([{ input: 'Support', request_key: 'question:brain-turn', mode: 'chat' }]);
  await expect(page).toHaveURL(/agent\/design\?brain_run=answer-turn/);
  await expect(page.getByText('Saved', { exact: true })).toHaveCount(1);
});

// P29: an answered or passed-over question card stays in the conversation as a read-only record ---------------------------
const asked = [
  { question: 'Do you sell **online** or in a shop?', choices: ['Online', 'In a shop', 'Both online and at weekend markets in the old harbour district, with delivery'], multi_select: false },
  { question: 'محصولات شما هر چند وقت یک‌بار می‌رسند؟', choices: ['روزانه', 'هفتگی'], multi_select: false }];
const withheld = { reason: 'tool_payload', sha256: `sha256:${'a'.repeat(64)}`, bytes: 200, never_reveal: true, reveal_ref: null };
/** The saved conversation as the host sends it: the question run (its tool part withheld, its card a visible part) and the answer run. */
const transcript = (reply: string | null) => ({ session_id: `brain:${workspace}`, latest_run_id: reply === null ? 'brain-turn' : 'answer-turn', messages: [
  { role: 'user', parts: [{ kind: 'text', id: 'brain-turn:0:0', text: 'Set up my shop bot.' }] },
  { role: 'assistant', parts: [{ kind: 'text', id: 'brain-turn:1:0', text: 'I have two questions before I design it.' }] },
  { role: 'assistant', parts: [
    { kind: 'tool', name: 'final_result', args: {}, id: 'brain-turn:2:0', state: 'completed', output: null, error: null, compacted: false, admin_withheld: withheld },
    { kind: 'question', id: 'brain-turn:2:0:question', questions: asked }] },
  ...(reply === null ? [] : [
    { role: 'user', parts: [{ kind: 'text', id: 'answer-turn:0:0', text: reply }] },
    { role: 'assistant', parts: [{ kind: 'text', id: 'answer-turn:1:0', text: 'Thanks, I will design for that.' }] }])] });

async function savedConversation(page: Page, reply: string | null) {
  await shell(page);
  await page.route('**/api/workspaces/*/brain/transcript', route => route.fulfill({ json: transcript(reply) }));
  await page.route('**/api/workspaces/*/brain/runs/answer-turn', route => route.fulfill({ json: { ...result, run_id: 'answer-turn', output: 'Thanks, I will design for that.' } }));
}

for (const { name, language, reply, region, recommended, chosen, picked, notPicked } of [
  { name: 'English', language: 'en', reply: 'In a shop\nهفتگی', region: 'Questions from your agent', recommended: '(Recommended)', chosen: 'Chosen',
    picked: ['In a shop', 'هفتگی'], notPicked: ['Online', 'روزانه'] },
  { name: 'Persian', language: 'fa', reply: 'Online\nروزانه', region: 'پرسش‌های دستیار شما', recommended: '(پیشنهادی)', chosen: 'انتخاب‌شده',
    picked: ['Online', 'روزانه'], notPicked: ['In a shop', 'هفتگی'] },
]) {
  test(`P29 an answered question card stays in the history as a read-only record, ${name}, at phone width`, async ({ page }, info) => {
    await page.setViewportSize({ width: 390, height: 844 });
    await page.addInitScript(value => { localStorage.setItem('agentogami_studio_language', value); }, language);
    await savedConversation(page, reply);
    await page.goto(`/workspaces/${workspace}/studio`);
    const record = page.getByLabel(region);
    await expect(record).toHaveCount(1);
    await expect(record).toBeVisible();
    // The brain's words, exactly as the live card shows them (the question as Markdown, the first choice recommended, the agent's text untouched).
    await expect(record).toContainText('Do you sell online or in a shop?');
    await expect(record).toContainText(asked[1].question);
    await expect(record.getByRole('listitem')).toHaveCount(5);
    await expect(record.getByRole('listitem').filter({ hasText: /^Online/ })).toContainText(recommended);
    // The choices the reply picked are marked; the others are not.
    const choice = (text: string) => record.getByRole('listitem').filter({ hasText: new RegExp(`^${text}`) });
    for (const text of picked) await expect(choice(text)).toContainText(chosen);
    for (const text of notPicked) await expect(choice(text)).not.toContainText(chosen);
    // Read only: nothing to type into or press, and the client's answer is the next message of the conversation.
    await expect(record.getByRole('button')).toHaveCount(0);
    await expect(record.getByRole('textbox')).toHaveCount(0);
    await expect(page.getByRole('button', { name: /Send answer|ارسال پاسخ/ })).toHaveCount(0);
    await expect(page.getByLabel('Your message').filter({ hasText: 'Set up my shop bot.' })).toBeVisible();
    const reader = page.getByLabel('Your message').filter({ hasText: reply.split('\n')[0] });
    await expect(reader).toBeVisible();
    const [asking, recorded, answering] = await Promise.all([
      page.getByLabel('Brain message').filter({ hasText: 'I have two questions' }).boundingBox(), record.boundingBox(), reader.boundingBox()]);
    expect(asking!.y).toBeLessThan(recorded!.y);
    expect(recorded!.y).toBeLessThan(answering!.y);
    if (language === 'fa') { await expect(record).toHaveAttribute('dir', 'rtl'); await expect(record).toHaveAttribute('lang', 'fa'); }
    else await expect(record).not.toHaveAttribute('dir', 'rtl');
    // The withheld tool part is not a card, and the page has no sideways scroll at phone width.
    await expect(page.getByText(/final_result|never_reveal|tool_payload/)).toHaveCount(0);
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), 'sideways scroll').toBe(true);
    expect(await record.evaluate(node => node.scrollWidth <= node.clientWidth), 'the record clips sideways').toBe(true);
    await page.screenshot({ path: info.outputPath(`answered-card-${language}.png`), fullPage: true });
  });
}

test('P29 a card passed over by typing in the composer is still a record, with nothing marked', async ({ page }) => {
  await savedConversation(page, 'Actually, I will sell at markets.');
  await page.goto(`/workspaces/${workspace}/studio`);
  const record = page.getByLabel('Questions from your agent');
  await expect(record).toHaveCount(1);
  await expect(record.getByRole('listitem')).toHaveCount(5);
  await expect(record).not.toContainText('Chosen');
  await expect(page.getByLabel('Your message').filter({ hasText: 'Actually, I will sell at markets.' })).toBeVisible();
});

test('P29 the live card is unchanged: it shows once, answers, and then becomes the record', async ({ page }) => {
  await shell(page);
  const output = { questions: [{ question: 'Which inbox?', choices: ['Support', 'Sales'], multi_select: false }] };
  const card = { kind: 'question', id: 'brain-turn:1:0:question', questions: output.questions };
  let answered = false;
  const saved = () => answered
    ? { session_id: `brain:${workspace}`, latest_run_id: 'answer-turn', messages: [
      { role: 'assistant', parts: [card] }, { role: 'user', parts: [{ kind: 'text', id: 'answer-turn:0:0', text: 'Support' }] },
      { role: 'assistant', parts: [{ kind: 'text', id: 'answer-turn:1:0', text: 'Your saved design answer.' }] }] }
    : { session_id: `brain:${workspace}`, latest_run_id: 'brain-turn', messages: [{ role: 'assistant', parts: [card] }] };
  await page.route('**/api/workspaces/*/brain/transcript', route => route.fulfill({ json: saved() }));
  await page.route('**/api/workspaces/*/brain/runs/brain-turn', route => route.fulfill({ json: { ...result, output } }));
  await page.route('**/api/runs/brain-turn', route => route.fulfill({ json: { ...result, output } }));
  await page.route('**/api/runs/brain-turn/question-context', route => route.fulfill({ json: {
    run_id: 'brain-turn', session_id: `brain:${workspace}`, mode: 'chat', output, answerable: true, continuation_run_id: null } }));
  await page.route('**/api/workspaces/*/brain/runs/answer-turn', route => route.fulfill({ json: { ...result, run_id: 'answer-turn' } }));
  await page.route('**/api/sessions/**/runs', route => { answered = true; return route.fulfill({ status: 202, json: { run_id: 'answer-turn' } }); });
  await page.goto(`/workspaces/${workspace}/studio?run=brain-turn`);
  const region = page.getByLabel('Questions from your agent');
  await expect(region).toHaveCount(1);       // the live card only: the saved copy of the card on screen is not shown a second time
  await expect(region.getByRole('button', { name: 'Support (Recommended)', exact: true })).toBeVisible();
  await expect(region.getByRole('textbox', { name: /Something else/ })).toBeVisible();
  await expect(region.getByRole('button', { name: 'Send answer' })).toBeVisible();
  await region.getByRole('button', { name: 'Support (Recommended)', exact: true }).click();
  await expect(page).toHaveURL(/agent\/design\?brain_run=answer-turn/);
  await expect(page.getByText('Your saved design answer.', { exact: true })).toBeVisible();
  await expect(region).toHaveCount(1);       // now the read-only record in the history
  await expect(region.getByRole('button')).toHaveCount(0);
  await expect(region.getByRole('listitem').filter({ hasText: 'Support' })).toContainText('Chosen');
  await expect(region.getByRole('listitem').filter({ hasText: 'Sales' })).not.toContainText('Chosen');
});

test('D9 a sent message is drawn only for the run that took it: after a question card is answered the old text is not drawn again, and the order is the saved one', async ({ page }) => {
  await shell(page);
  const output = { questions: [{ question: 'Which inbox?', choices: ['Support', 'Sales'], multi_select: false }] };
  const card = { kind: 'question', id: 'brain-turn:2:0:question', questions: output.questions };
  const first = 'Set up my shop bot.';
  let phase: 'none' | 'asked' | 'answered' = 'none';
  const saved = () => phase === 'none' ? { session_id: `brain:${workspace}`, latest_run_id: null, messages: [] }
    : { session_id: `brain:${workspace}`, latest_run_id: phase === 'asked' ? 'brain-turn' : 'answer-turn', messages: [
      { role: 'user', parts: [{ kind: 'text', id: 'brain-turn:0:0', text: first }] },
      { role: 'assistant', parts: [{ kind: 'text', id: 'brain-turn:1:0', text: 'One question before I design it.' }] },
      { role: 'assistant', parts: [card] },
      ...(phase === 'asked' ? [] : [
        { role: 'user', parts: [{ kind: 'text', id: 'answer-turn:0:0', text: 'Support' }] },
        { role: 'assistant', parts: [{ kind: 'text', id: 'answer-turn:1:0', text: 'Your saved design answer.' }] }])] };
  await page.route('**/api/workspaces/*/brain/transcript', route => route.fulfill({ json: saved() }));
  await page.route('**/api/workspaces/*/brain/runs/brain-turn', route => route.fulfill({ json: { ...result, output } }));
  await page.route('**/api/runs/brain-turn', route => route.fulfill({ json: { ...result, output } }));
  await page.route('**/api/runs/brain-turn/question-context', route => route.fulfill({ json: {
    run_id: 'brain-turn', session_id: `brain:${workspace}`, mode: 'chat', output, answerable: true, continuation_run_id: null } }));
  await page.route('**/api/workspaces/*/brain/runs/answer-turn', route => route.fulfill({ json: { ...result, run_id: 'answer-turn' } }));
  await page.route('**/api/sessions/**/runs', route => {
    const body = route.request().postDataJSON() as { input: string };
    phase = body.input === first ? 'asked' : 'answered';
    return route.fulfill({ status: 202, json: { run_id: body.input === first ? 'brain-turn' : 'answer-turn' } });
  });
  await page.goto(`/workspaces/${workspace}/studio`);
  await page.getByRole('textbox', { name: 'Message Brain' }).fill(first);
  await page.getByRole('button', { name: 'Send', exact: true }).click();
  await expect(page.getByLabel('Your message').filter({ hasText: first })).toHaveCount(1);   // at once, before the host has saved it
  const region = page.getByLabel('Questions from your agent');
  await expect(region.getByRole('button', { name: 'Support (Recommended)', exact: true })).toBeVisible();
  await region.getByRole('button', { name: 'Support (Recommended)', exact: true }).click();
  await expect(page).toHaveURL(/agent\/design\?brain_run=answer-turn/);
  await expect(page.getByText('Your saved design answer.', { exact: true })).toBeVisible();
  // The run on screen is the answer's: the first message is drawn once, from the saved history, and nothing sits after the latest reply.
  await expect(page.getByLabel('Your message').filter({ hasText: first })).toHaveCount(1);
  await expect(page.getByLabel('Your message')).toHaveCount(2);
  const order = await page.locator('[aria-label="Your message"], [aria-label="Brain message"]').evaluateAll(nodes => nodes.map(node => (node.textContent ?? '').replace(/^(You|Brain)/, '').trim()));
  expect(order).toEqual([first, 'One question before I design it.', 'Support', 'Your saved design answer.']);
});

test('T05.16 an uncertain admission owns Send and preserves a subsequently edited draft', async ({ page }) => {
  await shell(page);
  const bodies: unknown[] = [];
  await page.route('**/api/sessions/**/runs', route => {
    bodies.push(route.request().postDataJSON());
    return bodies.length === 1 ? route.abort('failed') : route.fulfill({ status: 202, json: { run_id: 'brain-turn' } });
  });
  await page.goto(`/workspaces/${workspace}/studio`);
  const box = page.getByRole('textbox', { name: 'Message Brain' });
  await box.fill('The original design request');
  await page.getByRole('button', { name: 'Send', exact: true }).click();
  await expect(page.getByRole('alert')).toContainText('Your message was not confirmed');
  await box.fill('A different draft for later');
  await page.getByRole('button', { name: 'Send', exact: true }).click();
  await expect(page.getByText(result.output, { exact: true })).toBeVisible();
  expect(bodies).toHaveLength(2);
  expect(bodies[1]).toEqual(bodies[0]);
  await expect(box).toHaveValue('A different draft for later');
});

test('T05.16 a failed canonical history read never falls back or admits a turn', async ({ page }) => {
  await shell(page);
  const legacy: string[] = [];
  const posts: string[] = [];
  page.on('request', request => {
    if (request.url().includes('/v1/workspaces/')) legacy.push(request.url());
    if (request.method() === 'POST') posts.push(request.url());
  });
  await page.route('**/api/workspaces/*/brain/transcript', route => route.fulfill({ status: 503, json: { error: 'unavailable' } }));
  await page.goto(`/workspaces/${workspace}/studio`);
  await expect(page.getByRole('alert')).toContainText('Design conversation unavailable');
  await page.getByRole('textbox', { name: 'Message Brain' }).fill('Do not start from invented history');
  await expect(page.getByRole('button', { name: 'Send', exact: true })).toBeDisabled();
  expect(legacy).toEqual([]);
  expect(posts).toEqual([]);
});

test('T05.16 preserves the patched scrollIntoView cleanup regression on native turns', async ({ page }) => {
  await shell(page);
  const errors: string[] = [];
  page.on('pageerror', error => errors.push(error.message));
  await page.addInitScript(() => {
    const original = Element.prototype.scrollIntoView;
    Element.prototype.scrollIntoView = function (...args) {
      original.apply(this, args);
      return Promise.resolve('extension return value') as unknown as void;
    };
  });
  await page.route('**/api/sessions/**/runs', route => route.fulfill({ status: 202, json: { run_id: 'brain-turn' } }));
  await page.goto(`/workspaces/${workspace}/studio`);
  await page.getByRole('textbox', { name: 'Message Brain' }).fill('Native scroll regression');
  await page.getByRole('button', { name: 'Send', exact: true }).click();
  await expect(page.getByText(result.output, { exact: true })).toBeVisible();
  await page.getByRole('link', { name: 'Ask Brain', exact: true }).first().click();
  await expect(page).toHaveURL('/');
  expect(errors).toEqual([]);
});

test('T05.16 cannot send into a canonical fresh session whose selected mode is unavailable', async ({ page }) => {
  await shell(page);
  let available = false;
  const posts: string[] = [];
  page.on('request', request => { if (request.method() === 'POST') posts.push(request.url()); });
  await page.route('**/api/workspaces/*/brain/transcript', route => route.fulfill({ json: {
    session_id: `session_${'a'.repeat(32)}`, latest_run_id: 'brain-turn', messages: [],
  } }));
  await page.route('**/api/workspaces/*/sessions/session_*/mode', route => route.fulfill(available ? { json: {
    session_id: `session_${'a'.repeat(32)}`, selected_mode: 'chat', updated_at: null,
  } } : { status: 404, json: { error: 'unknown workspace' } }));
  await page.goto(`/workspaces/${workspace}/studio`);
  await expect(page.getByText(result.output, { exact: true })).toBeVisible();
  await page.getByRole('textbox', { name: 'Message Brain' }).fill('Keep the source mode');
  await expect(page.getByRole('button', { name: 'Send', exact: true })).toBeDisabled();
  expect(posts).toEqual([]);
  available = true;
  await page.getByRole('button', { name: 'Try again', exact: true }).click();
  await expect(page.getByRole('button', { name: 'Send', exact: true })).toBeEnabled();
  expect(posts).toEqual([]);
});

test('T05.16 an uncertain retry keeps its original admission path when the canonical conversation changes', async ({ page }) => {
  await shell(page);
  let canonicalSession = `brain:${workspace}`;
  const writes: { path: string; body: unknown }[] = [];
  await page.route('**/api/workspaces/*/brain/transcript', route => route.fulfill({ json: {
    session_id: canonicalSession, latest_run_id: null, messages: [],
  } }));
  await page.route('**/api/workspaces/*/sessions/*/mode', route => route.fulfill({ json: {
    session_id: canonicalSession, selected_mode: 'chat', updated_at: null,
  } }));
  await page.route('**/api/sessions/**/runs', route => {
    writes.push({ path: decodeURIComponent(new URL(route.request().url()).pathname), body: route.request().postDataJSON() });
    return writes.length === 1 ? route.abort('failed') : route.fulfill({ status: 202, json: { run_id: 'brain-turn' } });
  });
  await page.goto(`/workspaces/${workspace}/studio`);
  const box = page.getByRole('textbox', { name: 'Message Brain' });
  await box.fill('Keep the original request destination');
  await page.getByRole('button', { name: 'Send', exact: true }).click();
  await expect(page.getByRole('alert')).toContainText('Your message was not confirmed');
  await box.fill('Keep this separate edited draft');
  canonicalSession = `session_${'b'.repeat(32)}`;
  const freshRead = page.waitForResponse(response => response.url().includes(`/sessions/${canonicalSession}/mode`));
  await page.evaluate(() => { window.dispatchEvent(new Event('offline')); window.dispatchEvent(new Event('online')); });
  await freshRead;
  await page.getByRole('button', { name: 'Retry sending', exact: true }).click();
  await expect(page.getByText(result.output, { exact: true })).toBeVisible();
  expect(writes).toHaveLength(2);
  expect(writes[1]).toEqual(writes[0]);
  await expect(box).toHaveValue('Keep this separate edited draft');
});

test('T05.16 queued text stays held in its original conversation after a canonical session change', async ({ page }) => {
  await shell(page);
  let canonicalSession = `brain:${workspace}`;
  let ended = false;
  const writes: { path: string; body: unknown }[] = [];
  await page.route('**/api/workspaces/*/brain/transcript', route => route.fulfill({ json: {
    session_id: canonicalSession, latest_run_id: 'brain-turn', messages: [],
  } }));
  await page.route('**/api/workspaces/*/sessions/*/mode', route => route.fulfill({ json: {
    session_id: canonicalSession, selected_mode: 'chat', updated_at: null,
  } }));
  await page.route('**/api/workspaces/*/brain/runs/*', route => route.fulfill({ json: {
    ...result, status: ended ? 'completed' : 'running', output: ended ? result.output : null,
  } }));
  await page.route('**/api/sessions/**/runs', route => {
    writes.push({ path: decodeURIComponent(new URL(route.request().url()).pathname), body: route.request().postDataJSON() });
    return route.fulfill({ status: 202, json: { run_id: 'queued-turn' } });
  });
  const events = await stream(page);
  try {
    await page.goto(`/workspaces/${workspace}/studio?run=brain-turn`);
    await events.connected(1);
    const box = page.getByRole('textbox', { name: 'Message Brain' });
    await box.fill('Hold this queued text in its original conversation');
    await page.getByRole('button', { name: 'Send', exact: true }).click();
    await expect(page.getByText('Queued message', { exact: true })).toBeVisible();
    await box.fill('A separate draft stays editable');
    canonicalSession = `session_${'c'.repeat(32)}`;
    const freshRead = page.waitForResponse(response => response.url().includes(`/sessions/${canonicalSession}/mode`));
    await page.evaluate(() => { window.dispatchEvent(new Event('offline')); window.dispatchEvent(new Event('online')); });
    await freshRead;
    ended = true;
    events.emit('run.completed', {}, 12);
    await expect(page.getByText('Saved', { exact: true })).toBeVisible();
    expect(writes).toEqual([]);
    await expect(page.getByText('Your queued message is held for its original conversation.', { exact: true })).toBeVisible();
    await expect(page.getByText('Hold this queued text in its original conversation', { exact: true })).toBeVisible();
    await expect(box).toHaveValue('A separate draft stays editable');
  } finally { await events.close(); }
});

test('T05.16 cached canonical history failure holds fresh input until an explicit send after recovery', async ({ page }) => {
  await viewAs(page, 'advanced');
  await shell(page);
  let unavailable = false;
  const writes: { path: string; body: unknown }[] = [];
  await page.route('**/api/workspaces/*/brain/transcript', route => route.fulfill(unavailable
    ? { status: 503, json: { error: 'unavailable' } }
    : { json: { session_id: `brain:${workspace}`, latest_run_id: null, messages: [
      { role: 'user', parts: [{ kind: 'text', text: 'Known canonical history', id: 'prior:0:0' }] },
    ] } }));
  await page.route('**/api/sessions/**/runs', route => {
    writes.push({ path: decodeURIComponent(new URL(route.request().url()).pathname), body: route.request().postDataJSON() });
    return route.fulfill({ status: 202, json: { run_id: 'brain-turn' } });
  });
  await page.goto(`/workspaces/${workspace}/studio`);
  await expect(page.getByText('Known canonical history', { exact: true })).toBeVisible();
  await expect(page.getByRole('button', { name: 'Chat', exact: true })).toHaveAttribute('aria-pressed', 'true');
  unavailable = true;
  await page.evaluate(() => { window.dispatchEvent(new Event('offline')); window.dispatchEvent(new Event('online')); });
  await expect(page.getByText('Design conversation unavailable', { exact: true })).toBeVisible();
  const box = page.getByRole('textbox', { name: 'Message Brain' });
  await box.fill('Keep this new draft until history can be read');
  const unexpected = page.waitForRequest(request => request.method() === 'POST' && request.url().includes('/api/sessions/'),
    { timeout: 750 }).catch(() => null);
  await box.press('Enter');
  await unexpected;
  expect(writes).toEqual([]);
  await expect(page.getByRole('button', { name: 'Send', exact: true })).toBeDisabled();
  await expect(box).toHaveValue('Keep this new draft until history can be read');
  await expect(page.getByText('Known canonical history', { exact: true })).toBeVisible();
  unavailable = false;
  await page.getByRole('button', { name: 'Retry loading conversation', exact: true }).click();
  await expect(page.getByRole('button', { name: 'Send', exact: true })).toBeEnabled();
  expect(writes).toEqual([]); // recovery alone never sends a fresh draft
  await page.getByRole('button', { name: 'Send', exact: true }).click();
  await expect(page.getByText(result.output, { exact: true })).toBeVisible();
  expect(writes).toEqual([{ path: `/api/sessions/brain:${workspace}/runs`,
    body: { input: 'Keep this new draft until history can be read', request_key: expect.any(String) } }]);
});

test('T05.16 cached canonical history failure holds a queued drain through terminal state', async ({ page }) => {
  await shell(page);
  let unavailable = false;
  let ended = false;
  const writes: { path: string; body: unknown }[] = [];
  await page.route('**/api/workspaces/*/brain/transcript', route => route.fulfill(unavailable
    ? { status: 503, json: { error: 'unavailable' } }
    : { json: { session_id: `brain:${workspace}`, latest_run_id: 'brain-turn', messages: [
      { role: 'user', parts: [{ kind: 'text', text: 'Known queued conversation', id: 'prior:0:0' }] },
    ] } }));
  await page.route('**/api/workspaces/*/brain/runs/*', route => {
    const runId = new URL(route.request().url()).pathname.split('/').at(-1);
    return route.fulfill({ json: { ...result, run_id: runId, status: ended ? 'completed' : 'running', output: ended ? result.output : null } });
  });
  await page.route('**/api/sessions/**/runs', route => {
    writes.push({ path: decodeURIComponent(new URL(route.request().url()).pathname), body: route.request().postDataJSON() });
    return route.fulfill({ status: 202, json: { run_id: 'queued-turn' } });
  });
  const events = await stream(page);
  try {
    await page.goto(`/workspaces/${workspace}/studio?run=brain-turn`);
    await events.connected(1);
    const box = page.getByRole('textbox', { name: 'Message Brain' });
    await box.fill('Drain only this queued request after recovery');
    await page.getByRole('button', { name: 'Send', exact: true }).click();
    await expect(page.getByText('Queued message', { exact: true })).toBeVisible();
    await box.fill('A separate fresh draft stays editable');
    unavailable = true;
    await page.evaluate(() => { window.dispatchEvent(new Event('offline')); window.dispatchEvent(new Event('online')); });
    await expect(page.getByText('Design conversation unavailable', { exact: true })).toBeVisible();
    const unexpected = page.waitForRequest(request => request.method() === 'POST' && request.url().includes('/api/sessions/'),
      { timeout: 750 }).catch(() => null);
    ended = true;
    events.emit('run.completed', {}, 16);
    await expect(page.getByText('Saved', { exact: true })).toBeVisible();
    await unexpected;
    expect(writes).toEqual([]);
    await expect(page.getByText('Queued message', { exact: true })).toBeVisible();
    await expect(box).toHaveValue('A separate fresh draft stays editable');
    unavailable = false;
    await page.getByRole('button', { name: 'Retry loading conversation', exact: true }).click();
    await expect(page.getByText('Queued message', { exact: true })).toHaveCount(0);
    await expect(page).toHaveURL(/agent\/design\?brain_run=queued-turn/);
    expect(writes).toEqual([{ path: `/api/sessions/brain:${workspace}/runs`,
      body: { input: 'Drain only this queued request after recovery', request_key: expect.any(String) } }]);
    await expect(box).toHaveValue('A separate fresh draft stays editable');
  } finally { await events.close(); }
});

test('T05.16 cached history failure permits only the exact pinned uncertain retry', async ({ page }) => {
  await shell(page);
  let unavailable = false;
  const writes: { path: string; body: unknown }[] = [];
  await page.route('**/api/workspaces/*/brain/transcript', route => route.fulfill(unavailable
    ? { status: 503, json: { error: 'unavailable' } }
    : { json: { session_id: `brain:${workspace}`, latest_run_id: null, messages: [] } }));
  await page.route('**/api/sessions/**/runs', route => {
    writes.push({ path: decodeURIComponent(new URL(route.request().url()).pathname), body: route.request().postDataJSON() });
    return writes.length === 1 ? route.abort('failed') : route.fulfill({ status: 202, json: { run_id: 'brain-turn' } });
  });
  await page.goto(`/workspaces/${workspace}/studio`);
  const box = page.getByRole('textbox', { name: 'Message Brain' });
  await box.fill('Pin this original admission');
  await page.getByRole('button', { name: 'Send', exact: true }).click();
  await expect(page.getByRole('alert')).toContainText('Your message was not confirmed');
  await box.fill('Keep this different draft for later');
  unavailable = true;
  await page.evaluate(() => { window.dispatchEvent(new Event('offline')); window.dispatchEvent(new Event('online')); });
  await expect(page.getByText('Design conversation unavailable', { exact: true })).toBeVisible();
  await expect(page.getByRole('button', { name: 'Retry sending', exact: true })).toBeEnabled();
  expect(writes).toHaveLength(1);
  await page.getByRole('button', { name: 'Retry sending', exact: true }).click();
  await expect(page.getByText(result.output, { exact: true })).toBeVisible();
  expect(writes).toHaveLength(2);
  expect(writes[1]).toEqual(writes[0]);
  expect(writes[0]).toEqual({ path: `/api/sessions/brain:${workspace}/runs`,
    body: { input: 'Pin this original admission', request_key: expect.any(String) } });
  await expect(box).toHaveValue('Keep this different draft for later');
  await expect(page.getByRole('button', { name: 'Send', exact: true })).toBeDisabled();
});
