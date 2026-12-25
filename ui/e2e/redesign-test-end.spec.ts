import { expect, test, type Page } from '@playwright/test';
import { mkdirSync } from 'node:fs';
import { join } from 'node:path';
import { persian } from './e2e-b-lib';
import { nextOf } from './next-fixture';
import { journeyHost, liveView, moveTo, stateOf, WS } from './journey-fixtures';

/** What the agent page says in the seconds in which something ends: a self-test, or a live agent the person stops. No sentence of the state
 * before stands beside one of the state after. Fixture host at the network edge, as in the other redesign specs. */
const agent = `/workspaces/${WS}/agent`;
const strip = (page: Page) => page.getByRole('region', { name: 'Where things stand' });
const LANGUAGES = ['en', 'fa'] as const;

async function shot(page: Page, name: string) {
  const dir = process.env.SHOT_DIR;
  if (!dir) return;
  mkdirSync(dir, { recursive: true });
  await page.screenshot({ path: join(dir, `${name}.png`) });
}

const result = (id: string) => ({ role: 'assistant', parts: [{ kind: 'record', id: `record:eval:${id}`, record: 'self_test', at: '2026-11-29T09:05:00+00:00',
  version: null, count: 13, of: 13, graded: 13, untested: 0 }] });

// "Self-test finished: 13 of 13 …" and "The answers are being checked now." stood together until the next read of the running test.
for (const language of LANGUAGES) test(`the line of a running self-test goes when that test's result is in the conversation (${language})`, async ({ page }) => {
  await page.setViewportSize({ width: 1440, height: 900 });
  if (language === 'fa') await persian(page);
  const state = await journeyHost(page, 'testing');
  state.review = { ...state.review, self_test: { done: 13, total: 13, checking: true, evaluation_id: 'ev-2' } };
  const transcript = state.transcript as { messages: unknown[] };
  // the result of the test before it says nothing of this one
  state.transcript = { ...transcript, messages: [...transcript.messages, result('ev-1')] };
  await page.goto(`${agent}/design`);
  await expect(page.locator('.studio-record')).toHaveCount(1, { timeout: 15_000 });
  await expect(page.locator('.selftest-progress')).toBeVisible();
  state.transcript = { ...transcript, messages: [...transcript.messages, result('ev-1'), result('ev-2')] };
  await page.reload();
  await expect(page.locator('.studio-record')).toHaveCount(2, { timeout: 15_000 });
  await expect(strip(page)).toContainText(language === 'fa' ? 'بررسی' : 'checking the answers');   // the read is still the one from before the end
  await expect(page.locator('.selftest-progress')).toHaveCount(0);
  await shot(page, `test-result-line-${language}`);
});

// After the click on Stop the reads say "live" for some seconds, and then "stopping", for which the page had no words: the header said "The
// Brain finished its turn · nothing needs you", the API card "On", and the chat box, on a moment before, "Not set up yet".
for (const language of LANGUAGES) test(`a Stop is said everywhere from the click until the agent is stopped (${language})`, async ({ page }) => {
  await page.setViewportSize({ width: 1440, height: 900 });
  if (language === 'fa') await persian(page);
  const state = await journeyHost(page, 'live');
  state.live = { ...state.live, public_chat: 'ready', public_link: 'on', snippet: '<script src="x"></script>' };
  await page.route('**/api/workspaces/*/connect', route => route.fulfill({ json: { state: 'ready', agent: { slug: 'returns-ab3k7q', model: 'returns', name: 'Returns helper' },
    base_url: 'https://app.agentogami.com/agents/returns-ab3k7q/v1', mcp_url: 'https://app.agentogami.com/agents/returns-ab3k7q/mcp',
    limits: { runs_per_minute: 30, requests_per_minute: 120, concurrent_runs: 4, max_keys: 50 } } }));
  let answer: () => void = () => {};
  const held = new Promise<void>(resolve => { answer = resolve; });
  const stopping = { ...state.live, status: 'stopping', can_stop: false };
  await page.route('**/designer/live/stop', async route => { await held; state.live = stopping; return route.fulfill({ json: stopping }); });
  const cards = { widget: page.locator('#use-card-widget'), chat: page.locator('#use-card-chat'), api: page.locator('#use-card-api'), mcp: page.locator('#use-card-mcp') };
  await page.goto(`${agent}/use`);
  const words = language === 'fa' ? { header: 'دستیار شما در حال توقف است', state: 'در حال توقف', card: 'در حال توقف…', off: 'متوقف' }
    : { header: 'Your agent is stopping', state: 'Stopping', card: 'Stopping…', off: 'Your agent is stopped' };
  for (const card of Object.values(cards)) await expect(card).toHaveAttribute('data-state', 'on', { timeout: 15_000 });
  const none = await page.evaluate(() => { const seen: string[] = []; (window as unknown as { seen: string[] }).seen = seen;
    new MutationObserver(() => { const text = [...document.querySelectorAll('.status-strip, .use-card')].map(node => node.textContent).join(' | '); if (seen.at(-1) !== text) seen.push(text); })
      .observe(document.body, { subtree: true, childList: true, characterData: true }); return seen.length; });
  expect(none).toBe(0);
  await cards.chat.getByRole('button', { name: language === 'fa' ? 'توقف دستیار' : 'Stop the agent' }).click();
  await page.getByRole('dialog').getByRole('button', { name: language === 'fa' ? 'توقف دستیار' : 'Stop the agent' }).click();
  // the host has not answered yet, and every read still says "live"
  await expect(strip(page)).toContainText(words.header, { timeout: 1500 });
  for (const card of Object.values(cards)) { await expect(card).toContainText(words.card, { timeout: 500 }); await expect(card).toHaveAttribute('data-state', 'off'); }
  await shot(page, `stopping-${language}`);
  // answered; the header's own read is slower than the answer
  await page.route(url => url.pathname.endsWith(`/${WS}/next`), async route => { const json = nextOf(WS, { review: state.review, live: state.live, version: 1, run: { ...state.run, run_id: state.runId } });
    await new Promise(resolve => setTimeout(resolve, 1200)); return route.fulfill({ json }); });
  answer();
  await expect(page.getByRole('dialog')).toHaveCount(0);
  await expect(strip(page)).toContainText(words.header);
  await page.waitForTimeout(2500);
  await expect(strip(page)).toContainText(words.header);
  state.live = { ...liveView({ status: 'stopped', can_start: true }), version: (stateOf('live').live as { version: unknown }).version };
  await expect(strip(page)).toContainText(words.off, { timeout: 15_000 });
  const seen = (await page.evaluate(() => (window as unknown as { seen: string[] }).seen)).join('\n');
  const clicked = seen.slice(seen.indexOf(words.header));
  for (const wrong of language === 'fa' ? ['هنوز راه‌اندازی نشده', 'نوبت مغز تمام شد', 'روشن · در حال پاسخ‌گویی'] : ['Not set up yet', 'finished its turn', 'On · answering']) expect(clicked).not.toContain(wrong);
});

// While a version was going live the side panel showed the heading "Needs you" with nothing under it.
for (const language of LANGUAGES) test(`the side panel has no "Needs you" heading while nothing stands under it (${language})`, async ({ page }) => {
  await page.setViewportSize({ width: 1440, height: 900 });
  if (language === 'fa') await persian(page);
  const state = await journeyHost(page, 'going-live');
  await page.goto(`${agent}/design?sheet=tests`);
  const side = page.locator('#origami-sheet .needs-side');
  await expect(side.locator('.needs-side-done')).toBeVisible({ timeout: 15_000 });
  const heading = side.getByRole('heading', { name: language === 'fa' ? 'منتظر شما' : 'Needs you', exact: true });
  await expect(heading).toHaveCount(0);
  await shot(page, `going-live-side-${language}`);
  moveTo(state, 'live');
  await expect(side.locator('.needs-side-calm')).toBeVisible({ timeout: 15_000 });
  await expect(heading).toHaveCount(1);
});

// The line of a Start again did not reach the open conversation until a reload (walk of 2026-12-25): neither the test nor the live step moves
// at a Start or a Stop, which were the only things that had the conversation read again, besides the Go live click.
for (const language of LANGUAGES) test(`Start again and Stop put their line in the open conversation without a reload (${language})`, async ({ page }) => {
  await page.setViewportSize({ width: 1440, height: 900 });
  if (language === 'fa') await persian(page);
  const state = await journeyHost(page, 'live');
  const version = (stateOf('live').live as { version: unknown }).version;
  state.live = { ...liveView({ status: 'stopped', can_start: true }), version };
  const transcript = state.transcript as { messages: unknown[] };
  const record = (id: string, kind: string) => ({ role: 'assistant', parts: [{ kind: 'record', id: `record:${id}`, record: kind, at: '2026-11-29T09:05:00+00:00', version: 1, count: null }] });
  // as the host: the line is in its transcript once it has answered the click
  await page.route('**/designer/live/start', route => {
    state.live = { ...liveView({ status: 'starting', step: 'Starting the agent' }), version };
    state.transcript = { ...transcript, messages: [...transcript.messages, record('ev_1', 'start')] };
    return route.fulfill({ json: state.live });
  });
  await page.route('**/designer/live/stop', route => {
    state.live = { ...liveView({ status: 'stopped', can_start: true }), version };
    state.transcript = { ...transcript, messages: [...transcript.messages, record('ev_1', 'start'), record('ev_2', 'stop')] };
    return route.fulfill({ json: state.live });
  });
  const words = language === 'fa' ? { start: 'راه‌اندازی دوباره', started: 'دکمهٔ راه‌اندازی دوبارهٔ نسخهٔ ۱ را زدید', stop: 'توقف دستیار', stopped: 'نسخهٔ ۱ را متوقف کردید' }
    : { start: 'Start again', started: 'You pressed Start again for version 1', stop: 'Stop the agent', stopped: 'You stopped version 1' };
  let loads = 0;
  page.on('load', () => { loads++; });
  await page.goto(`${agent}/design`);
  await expect(page.getByText('I will look at your site and your return policy.')).toBeVisible();
  await expect(page.locator('.studio-record')).toHaveCount(0);
  await page.locator('header.agent-page-heading .golive-trigger').click();
  await page.getByRole('dialog').getByRole('button', { name: words.start, exact: true }).click();
  await expect(page.locator('.studio-record > span')).toHaveText([words.started], { timeout: 5000 });
  // the agent is up again, and the person stops it from the Use tab, then returns to the conversation
  state.live = { ...(stateOf('live').live as Record<string, unknown>) };
  await page.locator(`a[href$="/agent/use"]`).first().click();
  await page.locator('#use-card-chat').getByRole('button', { name: words.stop }).click({ timeout: 20_000 });
  await page.getByRole('dialog').getByRole('button', { name: words.stop }).click();
  await expect(page.locator('.studio-record > span').last()).toHaveText(words.stopped, { timeout: 5000 });
  expect(loads).toBe(1);
});

// At the end of a self-test the platform starts a turn of the Brain to tell the result. Until the page's live stream of that turn was open, its
// row read "Activity paused · 0s" and the header "Working · 0s" (walk of 2026-12-25): the host says the turn runs, so it is not paused, and no
// time is said before a whole second of it is known.
for (const language of LANGUAGES) test(`a running turn whose live stream is not open yet is working, not paused at 0s (${language})`, async ({ page }) => {
  await page.setViewportSize({ width: 1440, height: 900 });
  if (language === 'fa') await persian(page);
  const state = await journeyHost(page, 'live');
  state.live = { ...liveView({ status: 'stopped', can_start: true }), version: (stateOf('live').live as { version: unknown }).version };
  state.run = { ...state.run, status: 'running', output: null };
  await page.route('**/api/runs/*/events*', () => { /* the stream is asked for and not answered yet */ });
  await page.goto(`${agent}/design`);
  const words = language === 'fa' ? { working: 'در حال کار', paused: 'فعالیت متوقف است', stop: 'توقف', zero: '۰ ثانیه' }
    : { working: 'Working', paused: 'Activity paused', stop: 'Stop', zero: '0s' };
  const row = page.locator('.run-activity');
  await expect(row).toContainText(words.working);
  await expect(row).not.toContainText(words.paused);
  await expect(row.locator('.run-now-time')).toHaveCount(0);
  await expect(strip(page)).not.toContainText(words.zero);
  // the turn is real, so it can be stopped; and its time shows once there is one
  await expect(page.getByRole('button', { name: words.stop, exact: true })).toBeVisible();
  await expect(row.locator('.run-now-time')).toBeVisible({ timeout: 5000 });
  await expect(row.locator('.run-now-time')).not.toContainText(words.zero);
});
