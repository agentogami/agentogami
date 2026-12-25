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
