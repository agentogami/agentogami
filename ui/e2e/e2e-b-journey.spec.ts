import { expect, test, type Page } from '@playwright/test';
import { WS, mockHost, runResult, shot, shotOf, sseStream } from './e2e-b-lib';

// Lane-A fixes in the run chrome and the approval card: D9 (the message shows at once), D10 (Refresh approval retries the
// refresh route), D12 (focus after a keyboard decision), D20 (Enter while the conversation reloads is kept, not dropped).
test.use({ viewport: { width: 1280, height: 1000 } });
const design = (run = '') => `/workspaces/${WS}/agent/design${run ? `?brain_run=${run}` : ''}`;

test('D9 the message the person just sent shows at once, and again after a reload while its run still works', async ({ page }) => {
  const host = await mockHost(page);
  const events = await sseStream(page);
  try {
    await page.goto(design());
    const greeting = page.getByText('Hi — I design agents.');
    await expect(greeting).toBeVisible();
    await page.getByRole('textbox', { name: 'Message Brain' }).fill('I need an FAQ assistant for my shop');
    await page.getByRole('button', { name: 'Send', exact: true }).click();
    await expect(page).toHaveURL(/brain_run=run-2/);
    await page.waitForTimeout(600);
    await shot(page, 'd9-first-message-en');
    const mine = page.getByLabel('Your message');
    await expect(mine).toContainText('I need an FAQ assistant for my shop');
    await expect(greeting).toHaveCount(0);
    expect(host.run.status).toBe('running');
    await page.reload();                                       // mid-run: the saved conversation does not hold the message yet
    await page.waitForTimeout(600);
    await shot(page, 'd9-after-reload-en');
    await expect(page.getByLabel('Your message')).toContainText('I need an FAQ assistant for my shop');
    await expect(page.getByText('Hi — I design agents.')).toHaveCount(0);
  } finally { await events.close(); }
});

test('D20 Enter right after a reply settles (the conversation is being read again) is kept and sent once, not dropped', async ({ page }) => {
  const host = await mockHost(page);
  host.run = runResult({ status: 'running' });
  const events = await sseStream(page);
  try {
    await page.goto(design('run-1'));
    await events.connected(1);
    let release!: () => void;
    host.holdTranscript = new Promise<void>(resolve => { release = resolve; });
    host.run = runResult({ status: 'completed', output: 'All done.' });
    events.emit('run.completed', { generation: 1, segment_id: 's1' }, 1);
    await expect(page.getByText('All done.')).toBeVisible();   // the turn settled; the saved conversation is being read again (held)
    const box = page.getByRole('textbox', { name: 'Message Brain' });
    await box.fill('And one more thing');
    await box.press('Enter');
    await page.waitForTimeout(400);
    await shot(page, 'd20-enter-while-reloading-en');
    expect(host.posts, 'nothing is sent while the conversation is still being read').toEqual([]);
    await expect(box).toHaveValue('And one more thing');       // and the message is not lost
    host.holdTranscript = null; release();
    await expect.poll(() => host.posts.length, { message: 'the kept message is sent once the conversation is ready' }).toBe(1);
    expect(host.posts[0].body).toEqual({ input: 'And one more thing', request_key: expect.any(String) });
  } finally { await events.close(); }
});

const choiceOf = (value: string, allowed: string[], extra: Record<string, unknown> = {}) => ({ value, allowed, default: true, revision: 0, ...extra });
const buildApproval = (card: Record<string, unknown> = {}, root: Record<string, unknown> = {}) => ({ approval_id: 'ap1', op_id: 'op1', digest: 'd',
  tool_version: '1', requested_by: 'u1', reviewers: { role: 'client', not_requester: false }, decided_by: null, policy_revision: 1,
  expires_at: new Date(Date.now() + 600000).toISOString(), revision: 0, status: 'pending', run_id: 'r1', tool: 'brain.build_agent', allow_for_session: true,
  args: {}, resource_key: null, description: JSON.stringify({ workspace_id: 'ws1', card: { purpose: 'Answer customer questions.',
    audience: choiceOf('customer', ['customer', 'internal']), profile: choiceOf('assist', ['assist', 'act']),
    knowledge_sources: ['Shipping FAQ', 'Refund policy'], connections: [], self_test_cap: { amount: 1_000_000, currency: 'USD', display: 'USD 1.00' }, ...card },
    metadata: { profile: 'assist', audience: 'customer', model: 'anthropic:claude-sonnet-4-6' }, ...root }) });
const openFixture = (page: Page, approval: unknown, extra = '') =>
  page.goto(`/e2e/designer-cards.html?card=approval${extra}&approval=${encodeURIComponent(JSON.stringify(approval))}`);
const REFRESH = '**/api/workspaces/ws1/composition/build-card/refresh';
const actor = { client_id: 'c', tenant_id: 't', subject_id: 'p' };

test('D10 when the refresh route failed (network), Refresh approval asks the route again and then reads the card, not only the approvals', async ({ page }) => {
  let refreshes = 0;
  let offline = true;
  await page.route('**/api/workspaces/ws1/composition/audience', route => route.fulfill({ json: { audience: 'internal', revision: 1, actor, content_hash: 'c' } }));
  await page.route(REFRESH, route => {
    refreshes++;
    return offline ? route.abort('connectionfailed') : route.fulfill({ json: { approval_id: 'ap1', revision: 1, description: 'x', build_manifest_hash: 'sha256:' + 'b'.repeat(64), refreshed: true } });
  });
  await openFixture(page, buildApproval());
  await page.getByRole('radio', { name: /Your team/ }).click();
  await expect(page.getByText('Your choice is saved, but the card could not be updated.')).toBeVisible();
  await shot(page, 'd10-refresh-dropped-en');
  expect(refreshes).toBe(1);
  offline = false;                                           // the network is back, so the host now prepares the card again
  await page.evaluate(next => { (window as unknown as { nextApproval: unknown }).nextApproval = next; },
    { ...buildApproval({ audience: choiceOf('internal', ['customer', 'internal'], { default: false, revision: 1 }) }, { metadata: { profile: 'assist', audience: 'internal', model: 'p:m' } }), revision: 1 });
  await page.getByRole('button', { name: 'Refresh approval' }).click();
  await expect.poll(() => refreshes, { message: 'the refresh route itself is asked again' }).toBe(2);
  await expect.poll(() => page.evaluate(() => (window as unknown as { approvalRefreshes?: number }).approvalRefreshes)).toBeGreaterThanOrEqual(1);
  await expect(page.getByRole('button', { name: 'Approve and build', exact: true })).toBeEnabled();   // the new card replaced the held one
  await shot(page, 'd10-refreshed-en');
});

test('D10 a refresh route that still fails keeps the card held and says so', async ({ page }) => {
  await page.route('**/api/workspaces/ws1/composition/audience', route => route.fulfill({ json: { audience: 'internal', revision: 1, actor, content_hash: 'c' } }));
  await page.route(REFRESH, route => route.abort('connectionfailed'));
  await openFixture(page, buildApproval());
  await page.getByRole('radio', { name: /Your team/ }).click();
  await expect(page.getByText('Your choice is saved, but the card could not be updated.')).toBeVisible();
  await page.getByRole('button', { name: 'Refresh approval' }).click();
  await expect(page.getByRole('alert').filter({ hasText: 'could not be updated' }).first()).toBeVisible();
  await expect(page.getByRole('button', { name: 'Approve and build', exact: true })).toBeDisabled();
});

test('D12 after a decision made by keyboard focus moves to the decision line, not to the page body', async ({ page }) => {
  await page.route('**/api/approvals/ap1', route => route.fulfill({ json: { approval_id: 'ap1', revision: 1, status: 'approved' } }));
  await openFixture(page, { ...buildApproval(), tool: 'write_file', description: 'Update your help file', args: {} });
  const allow = page.getByRole('button', { name: 'Allow once', exact: true });
  await allow.focus();
  await page.keyboard.press('Enter');
  // the line is the status itself: the sentence in it stands beside the note the person may have written
  const line = page.getByRole('status').filter({ hasText: /^You allowed Update your help file once\.$/ });
  await expect(line).toBeVisible();
  await expect(line).toBeFocused();
  await shot(page, 'd12-focus-after-decision-en');
});

test('D12 the same in the build card: Approve and build by keyboard leaves focus on the line', async ({ page }) => {
  await page.route('**/api/approvals/ap1', route => route.fulfill({ json: { approval_id: 'ap1', revision: 1, status: 'approved' } }));
  await openFixture(page, buildApproval());
  await page.getByRole('button', { name: 'Approve and build', exact: true }).focus();
  await page.keyboard.press('Enter');
  await expect(page.getByRole('status').filter({ hasText: /^You approved building your agent\.$/ })).toBeFocused();
});

test('D9 the first message from Home is on screen the moment the Design page opens, before its run has finished', async ({ page }) => {
  const host = await mockHost(page);
  // Slice 7: the brain's start_build card at Home makes the agent and sends its brief as the first message.
  await page.route(url => url.pathname === '/api/home/transcript', route => route.fulfill({ json: { session_id: 'home:fixture', latest_run_id: 'home-run', messages: [
    { role: 'user', parts: [{ kind: 'text', id: 'home-run:0:0', text: 'I need an FAQ assistant for my shop' }] },
    { role: 'assistant', parts: [{ kind: 'actions', id: 'home-run:1:0:actions', cards: [{ kind: 'start_build', label: 'Build my FAQ assistant', brief: 'I need an FAQ assistant for my shop' }] }] }] } }));
  await page.route(url => url.pathname === '/api/runs/home-run', route => route.fulfill({ json: runResult({ run_id: 'home-run', status: 'completed', output: 'Done.' }) }));
  await page.goto('/');
  await page.getByRole('button', { name: 'Earlier talk', exact: true }).click();
  await page.getByRole('button', { name: 'Build my FAQ assistant', exact: true }).click();
  await expect(page).toHaveURL(/agent\/design\?brain_run=run-2/);
  expect(host.created).toBe(1);
  await page.waitForTimeout(600);
  await shot(page, 'd9-from-home-en');
  await expect(page.getByLabel('Your message')).toContainText('I need an FAQ assistant for my shop');
  await expect(page.getByText('Hi — I design agents.')).toHaveCount(0);
});

test('D19 the build card names the model in words and lists the sources in name order (Advanced keeps the raw model id)', async ({ page }) => {
  await openFixture(page, buildApproval());
  const card = page.getByLabel('Approval request');
  await expect(card.getByLabel('Knowledge it reads').getByRole('listitem')).toHaveText(['Refund policy', 'Shipping FAQ']);   // given in the other order
  await expect(card.getByLabel('Model')).toContainText('Claude Sonnet 4.6');
  await expect(card.getByLabel('Model')).not.toContainText('anthropic');
  await shotOf(card.getByLabel('Model'), 'd19-build-card-model-en');
  await page.evaluate(() => { for (const key of Object.keys(localStorage)) if (key.startsWith('agentogami:view:')) localStorage.removeItem(key); localStorage.setItem('agentogami:view:local', 'advanced'); });
  await page.reload();
  await expect(page.getByLabel('Approval request').getByLabel('Model')).toContainText('Claude Sonnet 4.6');
  await expect(page.getByLabel('Approval request')).not.toContainText('anthropic');   // Advanced too
});
