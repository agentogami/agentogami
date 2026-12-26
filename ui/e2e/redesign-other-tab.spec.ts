/** One agent open in two tabs, and the header beside the cards of one tab: a Start or a Stop is said the same everywhere, at the same moment.
 * Fixture host at the network edge, as in the other redesign specs. */
import { expect, test, type BrowserContext, type Page } from '@playwright/test';
import { BUILD_ROW, clickedBefore, journeyHost, type JourneyState, liveView, stateOf, testReport, WS } from './journey-fixtures';

const strip = (page: Page) => page.getByRole('region', { name: 'Where things stand' });
const sheet = (page: Page) => page.locator('#origami-sheet');
const served = stateOf('live').live;
const moving = (status: 'starting' | 'stopping' | 'stopped') => ({ ...liveView({ status, can_start: status !== 'starting' }), version: served.version });   // the host says `can_start` from the Stop's answer on
const opened = (page: Page) => expect(page.getByText('I will look at your site and your return policy.')).toBeVisible({ timeout: 20_000 });

async function two(context: BrowserContext, tabs: readonly [string, string]) {
  const made = await Promise.all(tabs.map(async () => { const page = await context.newPage(); return { page, state: await journeyHost(page, 'live') }; }));
  const host = (change: (state: JourneyState) => void) => { for (const { state } of made) change(state); };
  return { first: made[0].page, second: made[1].page, host };
}

// The header takes the live state from `/next`; the live card reads the live view, once, and nothing had it read again when `/next` moved.
test('the live card follows the header when the agent is stopped elsewhere', async ({ page }) => {
  const state = await journeyHost(page, 'live');
  // a self-test runs beside the live agent, so the page asks where the agent stands every 3 s
  state.review = { ...state.review, gates: null, test: { state: 'running', passed: null, of: null }, self_test: { done: 3, total: 20, evaluation_id: 'ev-2' } };
  await page.goto(`/workspaces/${WS}/agent/design?sheet=tests`);
  await opened(page);
  await expect(sheet(page).getByText('Version 1 is live').first()).toBeVisible({ timeout: 15_000 });
  await page.waitForTimeout(3000);
  state.live = moving('stopped');
  await expect(page.locator('.golive-trigger')).toContainText('Stopped', { timeout: 10_000 });
  await expect(sheet(page).getByText('Version 1 is live')).toHaveCount(0, { timeout: 1500 });
  await expect(sheet(page).getByRole('button', { name: 'Start again', exact: true })).toBeVisible();
});

test('a Stop and a Start again pressed in one tab are said at once in the other', async ({ context }) => {
  test.setTimeout(90_000);
  const { first: use, second: talk, host } = await two(context, ['use', 'design']);
  await use.route('**/designer/live/stop', route => { host(state => { state.live = moving('stopping'); }); return route.fulfill({ json: moving('stopping') }); });
  await use.route('**/designer/live/start', route => { host(state => { state.live = moving('starting'); }); return route.fulfill({ json: moving('starting') }); });
  await use.goto(`/workspaces/${WS}/agent/use`);
  await talk.goto(`/workspaces/${WS}/agent/design?sheet=tests`);
  await opened(talk);
  await expect(sheet(talk).getByText('Version 1 is live').first()).toBeVisible({ timeout: 15_000 });
  await use.waitForTimeout(3000);   // both have read what they open with, and nothing moves by itself
  const reads: string[] = [];
  talk.on('request', request => { const { pathname } = new URL(request.url()); if (/\/(next|designer\/live|designer\/review)$/.test(pathname)) reads.push(pathname.split('/').at(-1)!); });

  await use.locator('#use-card-chat').getByRole('button', { name: 'Stop the agent' }).click();
  await use.getByRole('dialog').getByRole('button', { name: 'Stop the agent' }).click();
  await expect(strip(talk)).toContainText('Your agent is stopping', { timeout: 2000 });
  await expect(sheet(talk).getByText('Version 1 is live')).toHaveCount(0, { timeout: 500 });
  host(state => { state.live = moving('stopped'); });
  await expect(strip(talk)).toContainText('Your agent is stopped', { timeout: 6000 });
  await expect(sheet(talk).getByRole('button', { name: 'Start again', exact: true })).toBeVisible({ timeout: 1500 });
  await talk.waitForTimeout(3500);
  reads.length = 0;
  await talk.waitForTimeout(5000);
  expect(reads).toEqual([]);   // over again: nothing is asked on a clock

  await use.locator('#use-card-chat').getByRole('button', { name: 'Start again', exact: true }).click();
  await expect(strip(talk)).toContainText('going live', { ignoreCase: true, timeout: 2000 });
  await expect(sheet(talk).getByRole('button', { name: 'Start again', exact: true })).toHaveCount(0, { timeout: 500 });
  host(state => { state.live = { ...served }; });
  await expect(sheet(talk).getByText('Version 1 is live').first()).toBeVisible({ timeout: 6000 });
  await expect(talk.locator('.golive-trigger')).toContainText('Live');
});

// The two reads come in up to one poll apart: the header said "Stopped" while the cards said "Stopping…", with "Start again" in one of them.
for (const slow of ['next', 'designer/live'] as const) test(`the header and the cards leave "stopping" together, and only then is Start again offered (slow read: ${slow})`, async ({ page }) => {
  test.setTimeout(60_000);
  const state = await journeyHost(page, 'live');
  await page.route('**/designer/live/stop', route => { state.live = moving('stopping'); return route.fulfill({ json: state.live }); });
  await page.goto(`/workspaces/${WS}/agent/use`);
  const chat = page.locator('#use-card-chat');
  await chat.getByRole('button', { name: 'Stop the agent' }).click({ timeout: 20_000 });
  await page.route(url => url.pathname === `/api/workspaces/${WS}/${slow}`, async route => { await new Promise(resolve => setTimeout(resolve, 1500)); return route.fallback(); });
  await page.evaluate(() => { const seen: { now: string; at: number }[] = []; (window as unknown as { seen: typeof seen }).seen = seen;
    const look = () => { const card = document.querySelector('#use-card-chat')?.textContent ?? '', line = document.querySelector('.status-strip')?.textContent ?? '';
      const now = `header ${/is stopping/.test(line) ? 'stopping' : /is stopped/.test(line) ? 'stopped' : 'other'}, card ${/Stopping/.test(card) ? 'stopping' : 'other'}${/Start again/.test(card) ? ' with Start again' : ''}`;
      if (seen.at(-1)?.now !== now) seen.push({ now, at: performance.now() }); };
    new MutationObserver(look).observe(document.body, { subtree: true, childList: true, characterData: true }); });
  await page.getByRole('dialog').getByRole('button', { name: 'Stop the agent' }).click();
  await expect(strip(page)).toContainText('Your agent is stopping');
  await page.waitForTimeout(4000);
  state.live = moving('stopped');
  await expect(chat.getByRole('button', { name: 'Start again', exact: true })).toBeVisible({ timeout: 15_000 });
  await expect(strip(page)).toContainText('Your agent is stopped', { timeout: 15_000 });
  // what stood for a tenth of a second or longer: two parts of the page may draw the same answer a few milliseconds apart
  const all = await page.evaluate(() => (window as unknown as { seen: { now: string; at: number }[] }).seen);
  const seen = all.filter((entry, index) => (all[index + 1]?.at ?? Infinity) - entry.at >= 100).map(entry => entry.now);
  expect(seen.slice(seen.indexOf('header stopping, card stopping'))).toEqual(['header stopping, card stopping', 'header stopped, card other with Start again']);
});

test('the Tests page says once that a self-test starts', async ({ page }) => {
  const state = await journeyHost(page, 'built');
  clickedBefore(state, 'live');
  await page.route(url => url.pathname === `/api/workspaces/${WS}/quality`, route => route.fulfill({ json: testReport('e1', 18) }));
  await page.route(url => url.pathname === `/api/workspaces/${WS}/improvement`, route => route.fulfill({ json: { improve: { action: 'start_improvement', reason: 'x' },
    new_set_version: { action: 'nothing', reason: 'x' }, weekly: { action: 'nothing', reason: 'x' }, weekly_scheduled: false, baseline_evaluation_id: 'e1', candidates: [] } }));
  await page.route('**/api/workspaces/*/quality/evaluations', () => { /* on its way */ });
  await page.goto(`/workspaces/${WS}/agent/quality`);
  const improve = page.getByRole('region', { name: 'Improve your agent' }).getByRole('button', { name: 'Start improving' });
  await expect(improve).toBeEnabled({ timeout: 20_000 });
  await page.getByRole('button', { name: 'Run the self-test again', exact: true }).click();
  await expect(improve).toBeDisabled();
  await expect(page.getByText('Starting the self-test…')).toHaveCount(1);
});

/** A live agent's conversation at rest, its reads of `/next`, and the person leaving the page and coming back to it. */
async function resting(page: Page) {
  await page.addInitScript(() => {
    let hidden = false;
    Object.defineProperty(document, 'visibilityState', { get: () => hidden ? 'hidden' : 'visible' });
    Object.defineProperty(document, 'hidden', { get: () => hidden });
    (window as unknown as { look: (on: boolean) => void }).look = on => { hidden = !on; document.dispatchEvent(new Event('visibilitychange', { bubbles: true }));
      window.dispatchEvent(new Event(on ? 'focus' : 'blur')); };
  });
  const state = await journeyHost(page, 'live');
  const next: number[] = [];
  page.on('request', request => { if (new URL(request.url()).pathname === `/api/workspaces/${WS}/next`) next.push(Date.now()); });
  await page.goto(`/workspaces/${WS}/agent/design?sheet=tests`);
  await opened(page);
  await expect(sheet(page).getByText('Version 1 is live').first()).toBeVisible({ timeout: 15_000 });
  await page.waitForTimeout(3000);   // it has read what it opens with
  next.length = 0;
  const look = (on: boolean) => page.evaluate(value => (window as unknown as { look: (on: boolean) => void }).look(value), on);
  return { state, next, look };
}

test('a page the person comes back to reads once where the agent stands, and shows what changed meanwhile', async ({ page }) => {
  test.setTimeout(60_000);
  const { state, next, look } = await resting(page);
  await look(false);
  state.live = moving('stopped');   // on another device
  await page.waitForTimeout(16_000);
  expect(next).toHaveLength(0);
  await look(true);
  await expect(strip(page)).toContainText('Your agent is stopped', { timeout: 3000 });
  await expect(sheet(page).getByRole('button', { name: 'Start again', exact: true })).toBeVisible({ timeout: 3000 });
  await page.waitForTimeout(4000);
  expect(next).toHaveLength(1);
});

test('a return within 15 seconds of the last read asks nothing', async ({ page }) => {
  test.setTimeout(60_000);
  const { next, look } = await resting(page);
  await look(false);
  await page.waitForTimeout(2000);
  await look(true);
  await page.waitForTimeout(2000);
  expect(next).toHaveLength(0);
  await page.waitForTimeout(13_000);
  await look(false); await look(true);
  await expect.poll(() => next.length).toBe(1);   // older now: read once
  await page.waitForTimeout(1000);
  await look(false); await look(true);
  await page.waitForTimeout(2000);
  expect(next).toHaveLength(1);
});

test('a return while a read is on its way asks nothing more', async ({ page }) => {
  test.setTimeout(60_000);
  const { next, look } = await resting(page);
  await page.route(url => url.pathname === `/api/workspaces/${WS}/next`, async route => { await new Promise(resolve => setTimeout(resolve, 3000)); return route.fallback(); });
  await look(false);
  await page.waitForTimeout(16_000);
  await look(true);
  await expect.poll(() => next.length).toBe(1);
  await look(false); await look(true);
  await page.waitForTimeout(6000);   // the read is in, and none was kept waiting behind it
  expect(next).toHaveLength(1);
});

test('an open page of an agent at rest asks nothing on a clock', async ({ page }) => {
  test.setTimeout(90_000);
  const { next, look } = await resting(page);
  await page.waitForTimeout(40_000);
  expect(next).toHaveLength(0);
  await look(true);   // the window gets the focus: that is a return
  await expect.poll(() => next.length).toBe(1);
});

// A turn of the Brain the page did not start: asked in another tab, or on another device.
const box = (page: Page) => page.getByRole('textbox', { name: 'Message Brain' });
const bubble = (page: Page, text: string) => page.locator('.studio-msg').filter({ hasText: text });
const QUESTION = 'Which returns do you refuse?', ANSWER = 'Worn shoes, after thirty days.';
const text = (role: string, id: string, words: string) => ({ role, parts: [{ kind: 'text', id, text: words }] });
/** The conversation as the host has it once `runId` is its newest turn: a turn's messages are saved from its first step on. */
function turn(state: JourneyState, runId: string, saved: unknown[], run: Record<string, unknown>, approvals: unknown[] = []) {
  const before = stateOf('live').transcript as { messages: unknown[] };
  state.runId = runId; state.approvals = approvals;
  state.run = { ...state.run, run_id: runId, output: null, pending_approvals: [], ...run };
  state.transcript = { ...before, latest_run_id: runId, messages: [...before.messages, ...saved] };
}
const answered = (state: JourneyState, runId: string) => turn(state, runId,
  [text('user', `${runId}:0:0`, QUESTION), text('assistant', `${runId}:1:0`, ANSWER)], { status: 'completed', output: ANSWER });

/** The first tab asks; the host tells both tabs of the turn from then on. */
async function asks(first: Page, host: (change: (state: JourneyState) => void) => void, begun: (state: JourneyState) => void) {
  await first.route(url => /^\/api\/sessions\/.+\/runs$/.test(url.pathname), route => {
    if (route.request().method() !== 'POST') return route.fallback();
    host(begun);
    return route.fulfill({ status: 202, json: { run_id: 'run-2' } });
  });
  await box(first).fill(QUESTION);
  await box(first).press('Enter');
}

test('a question asked in one tab shows in the other at once, then its answer; the words typed there stay', async ({ context }) => {
  test.setTimeout(90_000);
  const { first, second, host } = await two(context, ['design', 'design']);
  for (const page of [first, second]) { await page.goto(`/workspaces/${WS}/agent/design`); await opened(page); }
  await box(second).fill('Half a thought');
  await second.waitForTimeout(3000);
  await asks(first, host, state => turn(state, 'run-2', [], { status: 'running' }));   // nothing of the turn is saved yet
  for (const page of [first, second]) {
    await expect(bubble(page, QUESTION)).toHaveCount(1, { timeout: 5000 });
    await expect(page.getByRole('button', { name: 'Stop', exact: true })).toBeVisible({ timeout: 5000 });
  }
  host(state => answered(state, 'run-2'));
  for (const page of [first, second]) {
    await expect(bubble(page, ANSWER)).toHaveCount(1, { timeout: 20_000 });
    await expect(bubble(page, QUESTION)).toHaveCount(1);
  }
  await expect(box(second)).toHaveValue('Half a thought');
  // the turn is over: the other tab is at rest again and asks nothing
  await second.waitForTimeout(6000);
  const reads: string[] = [];
  second.on('request', request => { const { pathname } = new URL(request.url()); if (/^\/api\/(workspaces|runs)\//.test(pathname) && !pathname.endsWith('/events')) reads.push(pathname); });
  await second.waitForTimeout(Number(process.env.REST_MS ?? 10_000));
  if (process.env.REST_MS) console.log(`at rest for ${process.env.REST_MS} ms: ${reads.length} reads ${reads.join(' ')}`);
  expect(reads).toEqual([]);
});

test('a turn that waits for an approval shows its card in both tabs', async ({ context }) => {
  test.setTimeout(90_000);
  const { first, second, host } = await two(context, ['design', 'design']);
  for (const page of [first, second]) { await page.goto(`/workspaces/${WS}/agent/design`); await opened(page); }
  await box(second).fill('Half a thought');
  await second.waitForTimeout(3000);
  await asks(first, host, state => turn(state, 'run-2', [text('user', 'run-2:0:0', QUESTION)],
    { status: 'waiting_approval', pending_approvals: ['ap-1'] }, [{ ...BUILD_ROW, run_id: 'run-2' }]));
  for (const page of [first, second]) await expect(page.getByLabel('Approval request')).toBeVisible({ timeout: 10_000 });
  await expect(box(second)).toHaveValue('Half a thought');
});

test('a turn asked on another device shows when the person comes back to the page', async ({ page }) => {
  test.setTimeout(90_000);
  const { state, look } = await resting(page);
  await box(page).fill('Half a thought');
  await look(false);
  answered(state, 'run-2');
  await page.waitForTimeout(16_000);
  await expect(bubble(page, ANSWER)).toHaveCount(0);
  await look(true);
  await expect(bubble(page, QUESTION)).toHaveCount(1, { timeout: 5000 });
  await expect(bubble(page, ANSWER)).toHaveCount(1);
  await expect(box(page)).toHaveValue('Half a thought');
});
