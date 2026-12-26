/** One agent open in two tabs, and the header beside the cards of one tab: a Start or a Stop is said the same everywhere, at the same moment.
 * Fixture host at the network edge, as in the other redesign specs. */
import { expect, test, type BrowserContext, type Page } from '@playwright/test';
import { clickedBefore, journeyHost, type JourneyState, liveView, stateOf, testReport, WS } from './journey-fixtures';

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
