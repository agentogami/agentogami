import { expect, test, type Page } from '@playwright/test';
import { sseStream } from './e2e-b-lib';
import { journeyHost, liveView, moveTo, runResult, WS, type JourneyState } from './journey-fixtures';

/** What the agent page says before the host has answered, and in the seconds after a Go live click: never a word that the facts, once
 * read, contradict. The host answers slowly here, as a busy one does. */
const agent = `/workspaces/${WS}/agent`;
const SHOTS = process.env.SHOT_DIR ?? '';
const strip = (page: Page) => page.getByRole('region', { name: 'Where things stand' });
const next = (url: URL) => url.pathname.endsWith(`/${WS}/next`);
const persian = (page: Page) => page.addInitScript(() => localStorage.setItem('agentogami_studio_language', 'fa'));

/** An agent whose version 1 was live and then stopped, with version 2 built, approved and not live yet. */
function stoppedWithNewVersion(state: JourneyState) {
  moveTo(state, 'new-version');
  state.live = liveView({ status: 'stopped', version: { name: 'Returns helper', version: 'v1', spec_hash: 'sha256:x' }, current: false });
}

/** Every text the header has shown since the call, read by the page itself so that a word shown for one moment is caught. */
async function watchHeader(page: Page) {
  await page.evaluate(() => {
    const seen: string[] = []; (window as unknown as { seen: string[] }).seen = seen;
    const note = () => { const text = [...document.querySelectorAll('.status-strip, .golive-trigger')].map(node => node.textContent).join(' | '); if (seen.at(-1) !== text) seen.push(text); };
    note(); new MutationObserver(note).observe(document.body, { subtree: true, childList: true, characterData: true });
  });
  return () => page.evaluate(() => (window as unknown as { seen: string[] }).seen);
}

for (const language of ['en', 'fa'] as const) test(`a new version put live after the old one was stopped: the header says it is going live, never "Stopped" (${language})`, async ({ page }) => {
  await page.setViewportSize({ width: 1440, height: 900 });
  if (language === 'fa') await persian(page);
  const state = await journeyHost(page, 'built');
  stoppedWithNewVersion(state);
  let slow = 0;
  const answered: string[] = [];
  await page.route(next, async route => { if (slow) await new Promise(resolve => setTimeout(resolve, slow)); return route.fallback(); });
  page.on('requestfinished', request => { if (next(new URL(request.url()))) answered.push('answered'); });
  page.on('requestfailed', request => { if (next(new URL(request.url()))) answered.push('cancelled'); });
  const events = await sseStream(page);
  try {
    await page.goto(`${agent}/design`);
    const golive = page.locator('.golive-trigger');
    await expect(golive).toBeVisible({ timeout: 15_000 });
    await golive.click();
    slow = 4000;   // longer than the 3 s after which the page asks for the live view again
    const header = await watchHeader(page);
    answered.length = 0;
    await page.locator('.golive-pop [data-autofocus]').click();
    await expect(strip(page)).toContainText(language === 'fa' ? 'در حال فعال شدن' : 'Going live');
    // the read of where the agent stands comes in although the live view is asked again every 3 s meanwhile
    await expect.poll(() => answered.includes('answered'), { timeout: 13_000 }).toBe(true);
    if (SHOTS) await page.screenshot({ path: `${SHOTS}/going-live-header-${language}.png` });
    const words = (await header()).slice(1);
    expect(words.filter(text => /Stopped|متوقف|nothing needs you/.test(text)), 'the header while the version starts').toEqual([]);
  } finally { await events.close(); }
});

test('Start again of a stopped agent: the header and the card say it is starting while the answer is on its way', async ({ page }) => {
  await page.setViewportSize({ width: 1440, height: 900 });
  const state = await journeyHost(page, 'going-live');
  const stopped = liveView({ status: 'stopped', version: { name: 'Returns helper', version: 'v1', spec_hash: 'sha256:x' }, can_start: true });
  state.live = stopped;
  await page.route('**/designer/live/start', async route => { await new Promise(resolve => setTimeout(resolve, 1500));
    state.live = liveView({ status: 'starting', step: 'Starting the agent' }); return route.fulfill({ json: state.live }); });
  await page.goto(`${agent}/design?sheet=tests`);
  await expect(strip(page)).toContainText('Stopped', { timeout: 15_000 });
  const card = page.locator('#origami-sheet').getByRole('region', { name: 'Go live' });
  await card.getByRole('button', { name: /^Start/ }).click();
  await expect(strip(page)).toContainText('Going live', { timeout: 1200 });
});

for (const language of ['en', 'fa'] as const) test(`before the facts of a built agent are read, the side sheet says nothing of them (${language})`, async ({ page }) => {
  await page.setViewportSize({ width: 1440, height: 900 });
  if (language === 'fa') await persian(page);
  const state = await journeyHost(page, 'built');
  let open: () => void = () => {};
  const held = new Promise<void>(resolve => { open = resolve; });
  await page.route(url => next(url) || new RegExp(`/api/workspaces/${WS}(/status)?$`).test(url.pathname), async route => { await held; return route.fallback(); });
  state.run = { ...state.run };
  await page.goto(`${agent}/design?sheet=tests`);
  const sheet = page.locator('#origami-sheet');
  const nothing = language === 'fa' ? 'اکنون کاری با شما ندارد' : 'Nothing needs you now';
  await expect(sheet.locator('.needs-side')).toBeVisible({ timeout: 15_000 });
  await expect(sheet.locator('.needs-side').getByRole('status')).toBeVisible();
  await expect(sheet.locator('.needs-side-calm')).toHaveCount(0);
  if (SHOTS) await page.screenshot({ path: `${SHOTS}/first-seconds-needs-${language}.png` });
  await sheet.getByRole('tab').first().click();
  await expect(sheet.locator('.origami-paper').getByRole('status')).toBeVisible();
  await expect(sheet).not.toContainText(language === 'fa' ? 'وقتی مغز دستیار را بسازد' : 'Once the Brain builds the agent');
  if (SHOTS) await page.screenshot({ path: `${SHOTS}/first-seconds-preview-${language}.png` });
  open();
  await expect(sheet.locator('.origami-try-console')).toBeVisible({ timeout: 15_000 });
  await sheet.getByRole('tab').nth(1).click();
  await expect(sheet.locator('.needs-side').getByRole('link').first()).toBeVisible();   // Go live waits: never "nothing"
  await expect(sheet).not.toContainText(nothing);
});

test('an agent with nothing built still says so once it is read', async ({ page }) => {
  await page.setViewportSize({ width: 1440, height: 900 });
  await journeyHost(page, 'key');
  await page.goto(`${agent}/design?sheet=try`);
  await expect(page.locator('#origami-sheet')).toContainText('Once the Brain builds the agent', { timeout: 15_000 });
});

test('the side sheet an address opens stays open when the conversation is read after the facts of the agent', async ({ page }) => {
  await page.setViewportSize({ width: 1440, height: 900 });
  await journeyHost(page, 'key');
  let read = false;
  await page.route(/\/brain\/transcript$/, async route => { await new Promise(resolve => setTimeout(resolve, 2000)); read = true; return route.fallback(); });
  await page.goto(`${agent}/design?sheet=try`);
  const sheet = page.locator('#origami-sheet');
  await expect(sheet).toContainText('Once the Brain builds the agent', { timeout: 15_000 });
  expect(read, 'the conversation is still on its way').toBe(false);
  await expect(page.getByRole('region', { name: 'Write-only credential card' }).first()).toBeVisible();
  await page.waitForTimeout(300);
  await expect(sheet).toBeVisible();
});

test('a page opened after the Brain read the test results does not say that it is reading them', async ({ page }) => {
  await page.setViewportSize({ width: 1440, height: 900 });
  const state = await journeyHost(page, 'built');
  state.runId = 'wake'; state.run = runResult({ run_id: 'wake' });
  state.transcript = { session_id: `brain:${WS}`, latest_run_id: 'wake', messages: [
    { role: 'assistant', parts: [{ kind: 'text', id: 'run-0:0:0', text: 'I started the self-test.' }] },
    { role: 'user', parts: [{ kind: 'event', event: 'autopilot_wake', id: 'wake:1:0' }] },
    { role: 'assistant', parts: [{ kind: 'text', id: 'wake:2:0', text: '18 of 20 passed.' }] }] };
  let open: () => void = () => {};
  const held = new Promise<void>(resolve => { open = resolve; });
  await page.route(/\/brain\/runs\/wake$/, async route => { await held; return route.fallback(); });
  await page.goto(`${agent}/design`);
  await expect(page.getByText('18 of 20 passed.')).toBeVisible({ timeout: 15_000 });
  await page.waitForTimeout(500);
  await expect(page.locator('.studio-wait')).toHaveCount(0);
  open();
  await page.waitForTimeout(500);
  await expect(page.locator('.studio-wait')).toHaveCount(0);
});

test('while a self-test counts up and the read of where the agent stands is slow, that read is never cancelled and the counter goes on', async ({ page }) => {
  await page.setViewportSize({ width: 1440, height: 900 });
  const state = await journeyHost(page, 'testing');
  let done = 0, cancelled = 0, asked = 0;
  // every read of the review card finds one more question done, as during a real self-test
  await page.route(/\/designer\/review$/, route => { state.review = { ...state.review, self_test: { done: ++done, total: 40 } }; return route.fallback(); });
  await page.route(next, async route => { asked++; await new Promise(resolve => setTimeout(resolve, 4500)); return route.fallback(); });
  page.on('requestfailed', request => { if (next(new URL(request.url()))) cancelled++; });
  await page.goto(`${agent}/design`);
  await expect.poll(() => asked).toBeGreaterThan(0);
  await page.waitForTimeout(500);
  const opened = cancelled;   // the development build mounts every page twice, and drops the first mount's read
  const counted = async () => Number(/(\d+) of 40/.exec(await strip(page).textContent() ?? '')?.[1] ?? 0);
  await expect.poll(counted, { timeout: 15_000 }).toBeGreaterThan(0);
  const first = await counted();
  await expect.poll(counted, { timeout: 20_000 }).toBeGreaterThan(first + 1);
  expect(asked).toBeGreaterThan(1);
  expect(cancelled - opened, 'reads the page cancelled itself').toBe(0);
});

// A walk through Studio with a real model: while a version was going live, "Nothing needs you now" stood under the going-live card.
for (const language of ['en', 'fa'] as const) test(`while a version is going live the side sheet does not say that nothing needs you (${language})`, async ({ page }) => {
  await page.setViewportSize({ width: 1440, height: 900 });
  if (language === 'fa') await persian(page);
  const state = await journeyHost(page, 'going-live');
  await page.goto(`${agent}/design?sheet=tests`);
  const sheet = page.locator('#origami-sheet');
  await expect(sheet).toContainText(language === 'fa' ? 'در حال فعال شدن' : 'going live', { timeout: 15_000 });
  await expect(sheet.locator('.needs-side')).toBeVisible();
  await expect(sheet.locator('.needs-side').getByRole('status')).toHaveCount(0);
  await expect(sheet.locator('.needs-side-calm')).toHaveCount(0);
  if (SHOTS) await page.screenshot({ path: `${SHOTS}/going-live-sheet-${language}.png` });
  // once it serves, the calm sentence is true again
  moveTo(state, 'live');
  await expect(sheet.locator('.needs-side-calm')).toBeVisible({ timeout: 15_000 });
});

// A walk through Studio with a real model: on an agent with a long history the side sheet first said "The built version" and only later
// "Version 5". Until the host has said the number, the line is a loading one, as the sheet's other facts are.
test('the side sheet says no version sentence before the version is known', async ({ page }) => {
  await page.setViewportSize({ width: 1440, height: 900 });
  await journeyHost(page, 'built');
  let open: () => void = () => {};
  const held = new Promise<void>(resolve => { open = resolve; });
  await page.route(/\/spec\/current$/, async route => { await held; return route.fallback(); });
  await page.goto(`${agent}/design?sheet=tests`);
  const sheet = page.locator('#origami-sheet');
  const report = sheet.getByRole('region', { name: 'Test report' });
  const tryCard = sheet.getByRole('region', { name: 'Try it' });
  await expect(report).toBeVisible({ timeout: 15_000 });
  await expect(tryCard).toBeVisible();
  for (const card of [report, tryCard]) {
    await expect(card.locator('header').getByRole('status')).toBeVisible();
    await expect(card).not.toContainText('The built version');
  }
  await sheet.getByRole('tab').first().click();
  await expect(sheet.locator('.origami-try-bar').getByRole('status')).toBeVisible();
  await expect(sheet.locator('.origami-try-bar')).not.toContainText('The built version');
  open();
  await expect(sheet.locator('.origami-try-bar')).toContainText('Version 1 ·');
  await sheet.getByRole('tab').nth(1).click();
  await expect(report.locator('header')).toContainText('Version 1');
  await expect(tryCard).toContainText('Version 1 ·');
});

test('a host that gives no version number still has the sheet say the built version', async ({ page }) => {
  await page.setViewportSize({ width: 1440, height: 900 });
  await journeyHost(page, 'built');
  await page.route(/\/spec\/current$/, route => route.fulfill({ json: { version: null, resolved: null } }));
  await page.goto(`${agent}/design?sheet=tests`);
  await expect(page.locator('#origami-sheet').getByRole('region', { name: 'Test report' }).locator('header')).toContainText('The built version', { timeout: 15_000 });
});
