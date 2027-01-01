import { expect, test, type Page } from '@playwright/test';
import { sseStream } from './e2e-b-lib';
import { join } from 'node:path';
import { HASH, journeyHost, liveView, runResult, WS, type JourneyState } from './journey-fixtures';

/** Small faults a walk of a real deployment found, one test each, on the journey's mock host. With SHOT_DIR set, each test also
 * keeps one picture of the fixed screen (named by the fault's number). */
const agent = `/workspaces/${WS}/agent`;
const trigger = (page: Page) => page.locator('header.agent-page-heading .golive-trigger');
const menu = (page: Page) => page.getByRole('dialog', { name: 'Go live' });

async function shot(page: Page, name: string) {
  if (process.env.SHOT_DIR) await page.screenshot({ path: join(process.env.SHOT_DIR, `${name}.png`) });
}

/** The account's plan has one live agent; `full`: another agent holds it. */
async function onePlace(page: Page, state: JourneyState, full: boolean) {
  const features = { live_agents: 1 };
  const plan = { key: 'free', name: 'Free', rank: 0, allowance: 1000, features, prices: {}, trial_days: null, description: null };
  await page.route('**/api/billing/plans', route => route.fulfill({ json: { project: 'agentogami', currency: 'usd', unit: 'credits', free_plan: 'free',
    credits: { name: 'Credits', packs: [], expire_after_days: null, require_subscription: false }, plans: [plan] } }));
  await page.route('**/api/billing/status', route => route.fulfill({ json: { account_id: 'acct-1', plan, subscription: null,
    allowance: { plan: 'free', total: 1000, used: 0, remaining: 1000, window_start: null, resets_at: null, suspended: false }, credits: 0, held: 0, available: 1000,
    unit: 'credits', features, next_credit_expiry: null, trial_available: false } }));
  await page.route('**/api/billing/live-slots', route => route.fulfill({ json: { allowed: 1 } }));
  await page.route('**/api/home', route => route.fulfill({ json: { agents: [
    { workspace_id: WS, name: 'Returns helper', status: state.step === 'live' ? 'live' : 'ready', version: 1, spend: null },
    ...(full ? [{ workspace_id: 'ws_0ffice0000001', name: 'Office assistant', status: 'live', version: 1, spend: null }] : [])] } }));
}

test('2: the header control says it opens a review, and the open panel holds the one strong Go live button', async ({ page }) => {
  await page.setViewportSize({ width: 1440, height: 900 });
  const state = await journeyHost(page, 'built');
  await page.goto(`${agent}/design`);
  await expect(trigger(page)).toHaveAccessibleName('Review and go live', { timeout: 15_000 });
  await expect(trigger(page)).toHaveClass(/ui-button--primary/);
  await trigger(page).click();
  await expect(menu(page).getByRole('button', { name: 'Approve and go live', exact: true })).toBeVisible();
  await expect(page.locator('.ui-button--primary:visible').filter({ hasText: /go live/i })).toHaveCount(1);
  await expect(trigger(page)).not.toHaveClass(/ui-button--primary/);
  await shot(page, '02-header-opens-review');
  expect(state.posts).toEqual([]);
});

test('3: with the plan\'s one live place taken, the header control says so instead of offering Go live', async ({ page }) => {
  await page.setViewportSize({ width: 1440, height: 900 });
  const state = await journeyHost(page, 'built');
  await onePlace(page, state, true);
  await page.goto(`${agent}/design`);
  await expect(trigger(page)).toHaveAccessibleName('Live place used by Office assistant', { timeout: 15_000 });
  await expect(trigger(page)).not.toHaveClass(/ui-button--primary/);
  await shot(page, '03-live-place-taken');
  await trigger(page).click();
  await expect(menu(page)).toContainText('Office assistant is using it');
  await expect(menu(page).getByRole('button', { name: /go live/i })).toHaveCount(0);
  expect(state.posts).toEqual([]);
});

test('4: an agent the person stopped is listed as stopped, outside "Needs you", with Start again as an ordinary link', async ({ page }) => {
  await page.setViewportSize({ width: 1440, height: 900 });
  const state = await journeyHost(page, 'live');
  state.live = liveView({ status: 'stopped', can_start: true, version: { name: 'Returns helper', version: 'v1', spec_hash: HASH } });
  await page.route('**/api/home', route => route.fulfill({ json: { agents: [
    { workspace_id: WS, name: 'Returns helper', status: 'ready', version: 1, spend: null, stopped: true }] } }));
  await page.goto('/agents');
  const card = page.getByRole('region', { name: 'Returns helper', exact: true });
  await expect(card).toContainText('Stopped', { timeout: 15_000 });
  await expect(card.getByRole('link', { name: 'Start again', exact: true })).toHaveAttribute('href', `${agent}/use`);
  await expect(card).not.toContainText('Needs you');
  await expect(page.getByRole('button', { name: 'Needs you', exact: true })).toContainText('0');
  await shot(page, '04-stopped-agent-not-in-needs-you');
  await page.getByRole('button', { name: 'Needs you', exact: true }).click();
  await expect(card).toHaveCount(0);
});

test('7: the working clock does not count the time an approval card waited for the person', async ({ page }) => {
  await page.setViewportSize({ width: 1440, height: 900 });
  await page.clock.install();
  const state = await journeyHost(page, 'build');
  const events = await sseStream(page), began = Date.now();
  await page.goto(`${agent}/design`);
  const approve = page.getByRole('button', { name: 'Approve and build', exact: true });
  await expect(approve).toBeVisible({ timeout: 15_000 });
  // the turn worked two seconds before it asked: the host's stamps say so, and say when it was answered
  await events.connected(1);
  events.emit('run.admitted', {}, 1, began - 2000);
  events.emit('approval.requested', {}, 2, began);
  await page.clock.fastForward('10:00');   // the card waits ten minutes for the person
  // The run goes on only once the person has answered.
  await page.route(/\/api\/approvals\/[^/]+$/, async (route) => {
    state.run = runResult({ status: 'running', output: null });
    state.approvals = [];
    await route.fallback();
    events.emit('approval.decided', {}, 3, began + 600_000);
  });
  await approve.click();
  const happening = page.getByRole('region', { name: 'Where things stand' }).locator('.status-strip-happening');
  await expect(happening).toContainText(/Working.* · \d+s/);
  await page.clock.fastForward(5000);
  await expect(happening).toContainText(/Working.* · ([5-9]|[1-3]\d)s/);
  await shot(page, '07-working-clock-after-approval');
  await events.close();
});

test('8: a browser that never saw the Start building card still shows the brief as the Brain\'s, not as the person\'s words', async ({ page }) => {
  await page.setViewportSize({ width: 1440, height: 900 });
  const brief = 'Build a returns assistant for an online shop. Answer from the return policy and hand hard cases to a person.';
  const state = await journeyHost(page, 'built');
  state.transcript = { session_id: `brain:${WS}`, latest_run_id: 'run-0', messages: [
    { role: 'user', parts: [{ kind: 'text', id: 'run-0:0:0', text: brief }] },
    { role: 'assistant', parts: [{ kind: 'text', id: 'run-0:1:0', text: 'I will start from your return policy.' }] }] };
  // the card is in an earlier Home conversation (a new agent opens a fresh one), so Talk asks for the turn that made this agent
  await page.route('**/api/home/transcript', route => route.fulfill({ json: { session_id: 'home:fixture:1', latest_run_id: null, messages: [] } }));
  await page.route(`**/api/home/transcript?brief_of=${WS}`, route => route.fulfill({ json: { session_id: 'home:fixture', latest_run_id: 'home-1', messages: [
    { role: 'user', parts: [{ kind: 'text', id: 'home-1:0:0', text: 'I need help with returns.' }] },
    { role: 'assistant', parts: [{ kind: 'actions', id: 'home-1:1:0:actions', cards: [{ kind: 'start_build', label: 'Start building', brief }] }] }] } }));
  await page.goto(`${agent}/design`);
  const mine = page.getByRole('article', { name: 'Your message' }).or(page.getByLabel('Your message', { exact: true }));
  await expect(mine).toContainText('I need help with returns.', { timeout: 15_000 });
  await expect(page.getByText('Brief from the Brain')).toBeVisible();
  await expect(page.getByText(brief)).toBeHidden();
  await shot(page, '08-brief-labelled-as-the-brains');
});

test('8: the brief is still the Brain\'s when files from Home went along with it; their names stand under the message', async ({ page }) => {
  const brief = 'Build a returns assistant for an online shop.\nAnswer from the return policy.';
  const state = await journeyHost(page, 'built');
  state.transcript = { session_id: `brain:${WS}`, latest_run_id: 'run-0', messages: [
    { role: 'user', parts: [{ kind: 'text', id: 'run-0:0:0', text: `${brief}\nI uploaded a document for my agent. Please read it.`, attachments: ['returns.pdf'] }] },
    { role: 'assistant', parts: [{ kind: 'text', id: 'run-0:1:0', text: 'I read your return policy.' }] }] };
  await page.route(`**/api/home/transcript?brief_of=${WS}`, route => route.fulfill({ json: { session_id: 'home:fixture', latest_run_id: 'home-1', messages: [
    { role: 'user', parts: [{ kind: 'text', id: 'home-1:0:0', text: 'I need help with returns.' }] },
    { role: 'assistant', parts: [{ kind: 'actions', id: 'home-1:1:0:actions', cards: [{ kind: 'start_build', label: 'Start building', brief }] }] }] } }));
  await page.goto(`${agent}/design`);
  const mine = page.getByRole('region', { name: 'Your message' });
  await expect(mine).toContainText('I need help with returns.', { timeout: 15_000 });
  await expect(mine.getByText('Brief from the Brain')).toBeVisible();
  await expect(mine.getByText('Answer from the return policy.')).toBeHidden();
  await expect(mine.getByText('I uploaded a document for my agent. Please read it.')).toBeVisible();
  await expect(mine.getByRole('list', { name: 'Files you attached' })).toContainText('returns.pdf');
});

test('10: a step that failed says why', async ({ page }) => {
  await page.setViewportSize({ width: 1440, height: 900 });
  await journeyHost(page, 'working');
  const frame = (event: string, data: unknown) => `event: ${event}\ndata: ${JSON.stringify(data)}\n\n`;
  await page.route('**/api/runs/*/events?*', route => route.fulfill({ status: 200, headers: { 'Content-Type': 'text/event-stream' },
    body: frame('tool.started', { tool_call_id: 'c1', tool: 'draft_note', preview: '{}' })
      + frame('tool.completed', { tool_call_id: 'c1', tool: 'draft_note', duration: 0.01, error: true,
        preview: '{"error": "The note is over its limit. Nothing was written."}' }) }));
  await page.goto(`${agent}/design`);
  await expect(page.getByText('Why: The note is over its limit. Nothing was written.')).toBeVisible({ timeout: 15_000 });
  await shot(page, '10-failed-step-with-its-reason');
});
