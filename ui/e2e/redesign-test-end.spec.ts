import { expect, test, type Page } from '@playwright/test';
import { mkdirSync } from 'node:fs';
import { join } from 'node:path';
import { persian } from './e2e-b-lib';
import { nextOf } from './next-fixture';
import { clickedBefore, journeyHost, liveView, moveTo, stateOf, testReport, WS } from './journey-fixtures';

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
  await expect(strip(page)).toContainText(language === 'fa' ? 'بررسی' : 'every answer is checked');   // the read is still the one from before the end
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
  let answer: () => void = () => {};   // the stream is asked for and not answered yet
  const began = new Date(Date.now() - 65_000).toISOString();
  await page.route('**/api/runs/*/events*', async route => { await new Promise<void>(resolve => { answer = resolve; });
    return route.fulfill({ status: 200, headers: { 'content-type': 'text/event-stream' },
      body: `id: 1\nevent: run.admitted\ndata: ${JSON.stringify({ run_id: state.runId, seq: 1, type: 'run.admitted', ts: began, payload: {} })}\n\n` }); });
  await page.goto(`${agent}/design`);
  const words = language === 'fa' ? { working: 'در حال کار', paused: 'فعالیت متوقف است', stop: 'توقف', zero: '۰ ثانیه' }
    : { working: 'Working', paused: 'Activity paused', stop: 'Stop', zero: '0s' };
  const row = page.locator('.run-activity');
  await expect(row).toContainText(words.working);
  await expect(row).not.toContainText(words.paused);
  await expect(row.locator('.run-now-time')).toHaveCount(0);
  await expect(strip(page)).not.toContainText(words.zero);
  // the turn is real, so it can be stopped; its time shows once the turn's own start is known, the same on both lines, never the page's own count
  await expect(page.getByRole('button', { name: words.stop, exact: true })).toBeVisible();
  await page.waitForTimeout(2500);
  await expect(row.locator('.run-now-time')).toHaveCount(0);
  answer();
  const minute = language === 'fa' ? /۱ دقیقه/ : /1m \d+s/;
  await expect(row.locator('.run-now-time')).toHaveText(minute, { timeout: 5000 });
  await expect(strip(page)).toContainText(minute, { timeout: 5000 });
});

// The host starts a self-test from a short run of its own in the Brain's session. While the click's answer is on its way, that run is the
// newest one, and the header of a live agent said "Working" for a moment: the Brain was doing nothing.
for (const language of LANGUAGES) test(`a click on "Run the self-test again" never says that the Brain works (${language})`, async ({ page }) => {
  await page.setViewportSize({ width: 1440, height: 900 });
  if (language === 'fa') await persian(page);
  const state = await journeyHost(page, 'live');
  clickedBefore(state, 'live');
  await page.route(url => url.pathname === `/api/workspaces/${WS}/quality`, route => route.fulfill({ json: testReport('e1', 18) }));
  const words = language === 'fa' ? { live: /نسخهٔ (1|۱) فعال است/, working: 'در حال کار', again: 'اجرای دوبارهٔ خودآزمایی', testing: /پرسیدن پرسش‌ها|آزمایش/ }
    : { live: /[Vv]ersion 1 is live/, working: 'Working', again: 'Run the self-test again', testing: /asking the questions|being tested/ };
  let answer: () => void = () => {};
  const held = new Promise<void>(resolve => { answer = resolve; });
  let posted = false;
  await page.route('**/api/workspaces/*/quality/evaluations', async route => {
    posted = true;
    state.runId = 'run-starts-the-test'; state.run = { ...state.run, status: 'running', output: null };
    await held;
    state.run = { ...state.run, status: 'completed', output: 'Started.' };
    state.review = { ...state.review, test: { state: 'running', passed: null, of: null }, self_test: { done: 0, total: 20, evaluation_id: 'ev-2' } };
    return route.fulfill({ status: 202, json: { evaluation_id: 'ev-2' } });
  });
  const header = page.locator('.status-strip-line');
  await page.goto(`${agent}/quality`);
  await expect(header).toContainText(words.live, { timeout: 15_000 });
  await page.getByRole('button', { name: words.again, exact: true }).click();
  await expect.poll(() => posted).toBe(true);
  // the page reads where the agent stands while the answer is still on its way (here: as after a key was saved)
  const read = page.waitForResponse(response => response.url().endsWith(`/${WS}/next`));
  await page.evaluate(() => window.dispatchEvent(new Event('agentogami:credential-changed')));
  await read;
  await page.waitForTimeout(500);
  await expect(header).not.toContainText(words.working);
  await expect(header).toContainText(words.live);
  await shot(page, `self-test-click-${language}`);
  answer();
  await expect(header).toContainText(words.testing, { timeout: 10_000 });
  // a turn of the Brain afterwards is said as before
  state.runId = 'run-report'; state.run = { ...state.run, status: 'running', output: null };
  await page.evaluate(() => window.dispatchEvent(new Event('agentogami:credential-changed')));
  await expect(header).toContainText(words.working, { timeout: 10_000 });
});

// The header says a test ended from one read and the report comes from another, asked after it: for a second or so the result of the test
// before stood beside a header that had already moved on.
for (const language of LANGUAGES) test(`the Tests page keeps the last result, marked as the previous test's, until the new one is read (${language})`, async ({ page }) => {
  await page.setViewportSize({ width: 1440, height: 900 });
  if (language === 'fa') await persian(page);
  const state = await journeyHost(page, 'testing');
  clickedBefore(state, 'live');
  state.review = { ...state.review, self_test: { done: 19, total: 20, evaluation_id: 'ev-2' } };
  let quality = testReport('e1', 18);
  let held: Promise<void> | null = null, release: () => void = () => {};
  await page.route(url => url.pathname === `/api/workspaces/${WS}/quality`, async route => { if (held) await held; return route.fulfill({ json: quality }); });
  const reading = language === 'fa' ? 'خودآزمایی تمام شد و نتیجه‌هایش در حال دریافت است. تا آن زمان، این‌ها نتیجه‌های آزمایش قبلی است.'
    : 'The self-test has finished and its results are being read. Until then, these are the results of the previous test.';
  const report = page.getByRole('region', { name: 'Latest report card' });
  const header = page.locator('.status-strip-line');
  await page.goto(`${agent}/quality`);
  await expect(report).toContainText(language === 'fa' ? '۱۸' : '18', { timeout: 15_000 });
  await expect(header).toContainText(language === 'fa' ? '۱۹ از ۲۰' : '19 of 20');
  // the test ends; the report of it is read a moment later
  held = new Promise<void>(resolve => { release = resolve; });
  quality = testReport('ev-2', 19);
  state.review = { ...state.review, self_test: null, test: { state: 'passed', passed: 19, of: 20 } };
  await expect(header).not.toContainText(language === 'fa' ? '۱۹ از ۲۰' : '19 of 20', { timeout: 10_000 });
  await expect(page.getByText(reading, { exact: true })).toBeVisible({ timeout: 500 });
  await expect(report).toContainText(language === 'fa' ? '۱۸' : '18');
  await shot(page, `result-being-read-${language}`);
  release();
  await expect(report).toContainText(language === 'fa' ? '۱۹' : '19', { timeout: 10_000 });
  await expect(page.getByText(reading, { exact: true })).toHaveCount(0);
});

// A test that was stopped or failed makes no new report: the page reads once more and then shows the one it has.
test('a test that ends without a new report leaves the last report on the page', async ({ page }) => {
  const state = await journeyHost(page, 'testing');
  clickedBefore(state, 'live');
  state.review = { ...state.review, self_test: { done: 3, total: 20, evaluation_id: 'ev-2' } };
  await page.route(url => url.pathname === `/api/workspaces/${WS}/quality`, route => route.fulfill({ json: testReport('e1', 18) }));
  const report = page.getByRole('region', { name: 'Latest report card' });
  await page.goto(`${agent}/quality`);
  await expect(page.locator('.status-strip-line')).toContainText('3 of 20', { timeout: 15_000 });
  await expect(report).toContainText('18');
  state.review = { ...state.review, self_test: null, test: { state: 'passed', passed: 18, of: 20 } };
  await expect(page.locator('.status-strip-line')).not.toContainText('3 of 20', { timeout: 10_000 });
  await expect(report).toContainText('18', { timeout: 5000 });
  await expect(page.getByText('its results are being read')).toHaveCount(0, { timeout: 5000 });
});

// After a test with failed questions the platform looks into them by itself, and starts doing so a moment after the test is over. A read made
// in that moment says nothing is running, so "Start improving" stood enabled for a fraction of a second.
const ready = { action: 'start_improvement', reason: 'The latest self-test ran on the current test set, so this agent can be improved now.' };
const improvement = (running: unknown) => ({ improve: running ? { action: 'nothing', reason: 'An improvement is already running.' } : ready,
  new_set_version: { action: 'nothing', reason: 'x' }, weekly: { action: 'nothing', reason: 'x' }, weekly_scheduled: false, baseline_evaluation_id: 'ev-2', candidates: [], running });
for (const language of LANGUAGES) test(`"Start improving" waits after a self-test until the platform's own look into it would show (${language})`, async ({ page }) => {
  await page.setViewportSize({ width: 1440, height: 900 });
  if (language === 'fa') await persian(page);
  const state = await journeyHost(page, 'testing');
  clickedBefore(state, 'live');
  state.review = { ...state.review, self_test: { done: 19, total: 20, evaluation_id: 'ev-2' } };
  let running: unknown = null;
  await page.route(url => url.pathname === `/api/workspaces/${WS}/quality`, route => route.fulfill({ json: testReport('e1', 18) }));
  await page.route(url => url.pathname === `/api/workspaces/${WS}/improvement`, route => route.fulfill({ json: improvement(running) }));
  const words = language === 'fa' ? { start: 'شروع بهتر کردن', ready: 'اکنون می‌توان این دستیار را بهتر کرد', looking: 'پلتفرم دارد پرسش‌هایی را که قبول نشدند بررسی می‌کند.', count: '۱۹ از ۲۰' }
    : { start: 'Start improving', ready: 'can be improved now', looking: 'The platform is looking into the questions that did not pass.', count: '19 of 20' };
  const button = page.getByRole('button', { name: words.start, exact: true });
  const header = page.locator('.status-strip-line');
  await page.goto(`${agent}/quality`);
  await expect(header).toContainText(words.count, { timeout: 15_000 });
  await expect(button).toBeDisabled();
  // from here on, every time the button could be pressed is noted
  await button.evaluate(node => { const seen = (window as unknown as { open: number }); seen.open = 0;
    new MutationObserver(() => { if (!(node as HTMLButtonElement).disabled) seen.open++; }).observe(node, { attributes: true, attributeFilter: ['disabled'] }); });
  state.review = { ...state.review, self_test: null, test: { state: 'issues', passed: 19, of: 20 } };
  await expect(header).not.toContainText(words.count, { timeout: 10_000 });
  await page.waitForTimeout(1000);
  await expect(page.locator('.quality-tab')).not.toContainText(words.ready);
  running = { kind: 'diagnosis', started_at: null };
  await expect(page.locator('.quality-tab')).toContainText(words.looking, { timeout: 10_000 });
  await expect(button).toBeDisabled();
  expect(await page.evaluate(() => (window as unknown as { open: number }).open), 'the button was never enabled').toBe(0);
});

test('"Start improving" is offered a few seconds after a self-test nothing is looked into', async ({ page }) => {
  const state = await journeyHost(page, 'testing');
  clickedBefore(state, 'live');
  state.review = { ...state.review, self_test: { done: 19, total: 20, evaluation_id: 'ev-2' } };
  await page.route(url => url.pathname === `/api/workspaces/${WS}/quality`, route => route.fulfill({ json: testReport('e1', 18) }));
  await page.route(url => url.pathname === `/api/workspaces/${WS}/improvement`, route => route.fulfill({ json: improvement(null) }));
  await page.goto(`${agent}/quality`);
  await expect(page.locator('.status-strip-line')).toContainText('19 of 20', { timeout: 15_000 });
  state.review = { ...state.review, self_test: null, test: { state: 'passed', passed: 20, of: 20 } };
  await expect(page.getByRole('button', { name: 'Start improving' })).toBeEnabled({ timeout: 12_000 });
  await expect(page.locator('.quality-tab')).toContainText('can be improved now');
});

// While a newer test ran, the side panel dropped the report card and its "20/20" badge and showed them again at the end. The last finished
// result stays, said to be the test before; it goes as that result once the header says the newer test ended.
for (const language of LANGUAGES) test(`the side panel keeps the result of the test before while a newer self-test runs (${language})`, async ({ page }) => {
  await page.setViewportSize({ width: 1440, height: 900 });
  if (language === 'fa') await persian(page);
  const state = await journeyHost(page, 'testing');
  let report = testReport('ev-1', 20), slow = 0;
  await page.route('**/api/workspaces/*/quality', async route => { const json = report; await new Promise(resolve => setTimeout(resolve, slow)); return route.fulfill({ json }); });
  await page.goto(`${agent}/design?sheet=tests`);
  const card = page.getByRole('region', { name: 'Test report', exact: true }), count = page.locator('.origami-tab-count');
  const before = language === 'fa' ? 'یک خودآزمایی تازه در حال اجراست. این‌ها نتیجه‌های آزمایش قبلی است.' : 'A new self-test is running. These are the results of the previous test.';
  const [passed20, passed19] = language === 'fa' ? ['۲۰', '۱۹'] : ['20', '19'];
  await expect(card).toContainText(before, { timeout: 15_000 });
  await expect(card.locator('strong')).toHaveText(passed20);
  await expect(count).toHaveText(`${passed20}/${passed20}`);
  await expect(count).toHaveAttribute('data-before', 'true');
  await shot(page, `side-panel-test-before-${language}`);
  // from here on: the older result is never on the page without the sentence that says it is the test before's
  await page.evaluate(([old, sentence]) => { const seen = window as unknown as { unmarked: number }; seen.unmarked = 0;
    new MutationObserver(() => { const node = document.querySelector('[aria-label="Test report"]');
      if (node?.querySelector('strong')?.textContent === old && !node.textContent!.includes(sentence)) seen.unmarked++; })
      .observe(document.body, { subtree: true, childList: true, characterData: true }); }, [passed20, before]);
  report = testReport('ev-2', 19); slow = 1500;
  state.review = { ...state.review, self_test: null, test: { state: 'issues', passed: 19, of: 20, failed: 1 },
    gates: { evaluation_id: 'ev-2', report_sha256: 'r'.repeat(64), phase: 'completed', gates: {}, failing: [], eligible: true, accepted_exceptions: [], passed: 19, of: 20 } };
  await expect(card.locator('strong')).toHaveText(passed19, { timeout: 25_000 });
  await expect(card).not.toContainText(before);
  await expect(count).toHaveText(`${passed19}/${passed20}`);
  await expect(count).not.toHaveAttribute('data-before', 'true');
  expect(await page.evaluate(() => (window as unknown as { unmarked: number }).unmarked)).toBe(0);
});


/** The header's read and the review card's, each answered on its own: in the seconds round a test's start and end one of them is older. */
async function twoReads(page: Page, first: Record<string, any>) {
  const host = { header: first, review: first, report: testReport('ev-1', 20) as Record<string, any> };
  await page.route(url => url.pathname === `/api/workspaces/${WS}/next`, route => route.fulfill({ json: nextOf(WS, { review: host.header, live: null, version: 1 }) }));
  await page.route(url => url.pathname === `/api/workspaces/${WS}/designer/review`, route => route.fulfill({ json: host.review }));
  await page.route(url => url.pathname === `/api/workspaces/${WS}/quality`, async route => { const json = host.report; await new Promise(resolve => setTimeout(resolve, 1500)); return route.fulfill({ json }); });
  return host;
}
const gatesOf = (evaluation: string, passed: number, more = {}) => ({ evaluation_id: evaluation, report_sha256: 'r'.repeat(64), phase: 'completed', gates: {}, failing: [], eligible: true,
  accepted_exceptions: [], passed, of: 20, failed: 20 - passed, ...more });
/** Notes for how long each named state stood on the page without a break; two parts of the page may be drawn some milliseconds apart. */
async function watchStates(page: Page) {
  await page.evaluate(() => {
    const seen = (window as unknown as { longest: Record<string, number> }).longest = {} as Record<string, number>, since: Record<string, number> = {};
    window.setInterval(() => {
      const card = document.querySelector('[aria-label="Test report"]'), body = document.body.textContent ?? '';
      const over = (document.querySelector('.status-strip-line')?.textContent ?? '').includes('19 of 20 tests passed');
      const now: Record<string, boolean> = { noResult: !card?.querySelector('strong')?.textContent, saysTesting: over && body.includes('It is being tested now') };
      for (const [name, on] of Object.entries(now)) { if (!on) delete since[name]; else { since[name] ??= performance.now(); seen[name] = Math.max(seen[name] ?? 0, performance.now() - since[name]); } }
    }, 20);
  });
  return () => page.evaluate(() => (window as unknown as { longest: Record<string, number> }).longest);
}

// The card was away for a second or two right after a test's start and again at its end, and the panel said "It is being tested now" beside a
// header that already had the result.
test('the side panel shows a result from the start of a self-test to the result of it, and says "being tested" no longer than the header', async ({ page }) => {
  test.setTimeout(60_000);
  await page.setViewportSize({ width: 1440, height: 900 });
  const state = await journeyHost(page, 'built');
  const finished = { ...state.review, test: { state: 'passed', passed: 20, of: 20, failed: 0 }, gates: gatesOf('ev-1', 20) } as Record<string, any>;
  const running = { ...finished, gates: null, test: { state: 'running' }, self_test: { done: 1, total: 20, evaluation_id: 'ev-2' } };
  const host = await twoReads(page, finished);
  await page.goto(`${agent}/design?sheet=tests`);
  const card = page.getByRole('region', { name: 'Test report', exact: true });
  await expect(card.locator('strong')).toHaveText('20', { timeout: 15_000 });
  const longest = await watchStates(page);
  // the start: the review card knows of the test before the header does
  host.review = running;
  await page.evaluate(() => window.dispatchEvent(new Event('focus')));
  await card.getByRole('button', { name: 'Run the self-test again' }).click();
  await expect.soft(card).toContainText('These are the results of the previous test', { timeout: 5000 });
  await page.waitForTimeout(1000);
  host.header = running;
  await expect(strip(page)).toContainText('1 of 20', { timeout: 20_000 });
  // the end: the header has the result, the review card and the report come later
  const after = { ...finished, test: { state: 'issues', passed: 19, of: 20, failed: 1 }, gates: gatesOf('ev-2', 19) };
  host.header = after;
  await expect(strip(page)).toContainText('19 of 20 tests passed', { timeout: 20_000 });
  await expect.soft(card.locator('strong')).toHaveText('19', { timeout: 1000 });
  await expect.soft(card).not.toContainText('the previous test');
  await page.waitForTimeout(1500);
  host.report = testReport('ev-2', 19); host.review = after;
  await page.waitForTimeout(7000);
  await expect(card.locator('strong')).toHaveText('19');
  const seen = await longest();
  expect.soft(seen.noResult ?? 0, 'ms without a result').toBeLessThan(100);
  expect.soft(seen.saysTesting ?? 0, 'ms "being tested" beside a header with the result').toBeLessThan(100);
});

test('the Improve section does not say that a self-test runs once the header has its result', async ({ page }) => {
  await page.setViewportSize({ width: 1440, height: 900 });
  const state = await journeyHost(page, 'testing');
  const running = { ...state.review, gates: null, test: { state: 'running' }, self_test: { done: 19, total: 20, evaluation_id: 'ev-2' } } as Record<string, any>;
  const host = await twoReads(page, running);
  let improve: unknown = { ...improvement(null), improve: { action: 'nothing', reason: 'A self-test is already running.' } };
  await page.route(url => url.pathname === `/api/workspaces/${WS}/improvement`, async route => { const json = improve; await new Promise(resolve => setTimeout(resolve, 800)); return route.fulfill({ json }); });
  await page.goto(`${agent}/quality`);
  const panel = page.getByRole('region', { name: 'Improve your agent' });
  await expect(panel).toContainText('A self-test is already running', { timeout: 15_000 });
  await expect(strip(page)).toContainText('19 of 20');
  host.header = { ...running, self_test: null, test: { state: 'passed', passed: 20, of: 20, failed: 0 }, gates: gatesOf('ev-2', 20) };
  await expect(strip(page)).toContainText('20 of 20 tests passed', { timeout: 20_000 });
  await expect(panel).not.toContainText('A self-test is already running', { timeout: 100 });
  improve = improvement(null); host.review = host.header; host.report = testReport('ev-2', 20);
  await expect(panel).toContainText('can be improved now', { timeout: 15_000 });
});

/** A finished test with no failed answer: what stands under its count, by why the other questions have no grade. */
const noData = 'the platform could not run this case: the test world cannot answer the stock of a size (no rows for it); this says nothing about your agent';
const waits = "this action waits for the client's confirmation in the live agent too, so the test could not try it; that is expected and no fault of the agent: Delete one task; the action itself was not sent in this test";
async function ended(page: Page, notGraded: string[], couldNotRun: string[], more: Record<string, unknown> = {}) {
  const state = await journeyHost(page, 'built');
  const passed = 20 - notGraded.length - couldNotRun.length;
  const gates = gatesOf('ev-1', passed, { failed: 0, untested: couldNotRun.length, incomplete: 0, incomplete_reason: null, eligible: false, ...more });
  const report = testReport('ev-1', passed) as Record<string, any>;
  const totals = { ...report.report.totals, failed: 0, indeterminate: notGraded.length, invalid: couldNotRun.length };
  report.report = { ...report.report, totals, current: { ...report.report.current, totals },
    failures: notGraded.map((why, n) => ({ id: `n${n}`, name: `Question n${n}`, result: 'indeterminate', source: 'client', tile: 'x', difficulty: 'normal', incomplete: false, mode: 'judge', before: 'none', why: [why], expected_kind: 'criteria', expected: [], answer: null })),
    untested: couldNotRun.map((why, n) => ({ id: `u${n}`, name: `Question u${n}`, why, passed_before: false })) };
  state.review = { ...state.review, test: { state: 'issues', passed, of: 20, failed: 0, untested: couldNotRun.length, stop_reason: more.incomplete_reason ?? null }, gates };
  await page.route(url => url.pathname === `/api/workspaces/${WS}/quality`, route => route.fulfill({ json: report }));
  await page.setViewportSize({ width: 1440, height: 900 });
  await page.goto(`${agent}/design?sheet=tests`);
  const card = page.getByRole('region', { name: 'Test report', exact: true });
  await expect(card.locator('strong')).toHaveText(String(passed), { timeout: 15_000 });
  return card;
}
const unfinished = 'The test could not finish';
const noTestData = 'The ones that could not run say nothing against your agent: the test data held nothing for what they looked up.';
// a new test may take another route and run them after all, so no sentence says what it will do
const promise = 'will not change';
const again = 'a new test may grade them';

test('questions the test data holds nothing for: the test did finish, and nothing is promised of a new one', async ({ page }) => {
  const card = await ended(page, ['the check could not tell'], [noData, noData]);
  await expect(card).toContainText(noTestData);
  await expect(card).not.toContainText(promise);
  await expect(card).toContainText(again);          // the one without a grade is said apart
  await expect(page.locator('body')).not.toContainText(unfinished);
  await page.goto(`${agent}/quality`);
  const list = page.getByRole('region', { name: 'Questions that could not run' });
  await expect(list).toContainText('not counted in the result above');
  await expect(list).not.toContainText('Accept the risk');
  await expect(list).not.toContainText('below');
});

test('questions without a grade in a test that ran to its end: a new test may grade them, unless they wait for the person', async ({ page }) => {
  const card = await ended(page, ['the check could not tell'], []);
  await expect(card).toContainText(again);
  await expect(page.locator('body')).not.toContainText(unfinished);
  await page.unrouteAll({ behavior: 'ignoreErrors' });
  const other = await ended(page, [waits], []);
  await expect(other).toContainText('waits for your confirmation; that is expected.');
  await expect(other).not.toContainText(promise);
  await expect(other).not.toContainText(again);
  await expect(page.locator('body')).not.toContainText(unfinished);
});

test('a test that stopped early still says that it could not finish', async ({ page }) => {
  const card = await ended(page, ['scheduled case has no result', 'scheduled case has no result'], [], { incomplete: 2, incomplete_reason: 'cap_reached' });
  await expect(card).toContainText(unfinished);
});

// "You can go live whatever it found" stood under the test of a version that was live.
test('the report of a live version says that it stays live, never that one can go live', async ({ page }) => {
  const state = await journeyHost(page, 'live');
  const gates = gatesOf('ev-1', 18);
  state.review = { ...state.review, test: { state: 'issues', passed: 18, of: 20, failed: 2 }, gates };
  await page.route(url => url.pathname === `/api/workspaces/${WS}/quality`, route => route.fulfill({ json: testReport('ev-1', 18) }));
  await page.setViewportSize({ width: 1440, height: 900 });
  await page.goto(`${agent}/design?sheet=tests`);
  const card = page.getByRole('region', { name: 'Test report', exact: true });
  await expect(card).toContainText('this version stays live whatever it found', { timeout: 15_000 });
  await expect(card).not.toContainText('you can go live');
  state.review = { ...state.review, test: { state: 'issues', passed: 18, of: 20, failed: 0 }, gates: { ...gates, failed: 0, incomplete: 2, incomplete_reason: 'cap_reached' } };
  await page.reload();
  await expect(card).toContainText('The test could not finish', { timeout: 15_000 });
  await expect(card).not.toContainText('you can go live');
});
