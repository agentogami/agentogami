/** One open page of an agent asks the host for each thing once, then only as often as the page shows something that moves. The host is mocked at
 * the network edge and answers as slowly as it does for a grown agent, so a read that starts beside an older one of the same route shows. */
import { expect, test, type Page } from '@playwright/test';
import { createServer, type ServerResponse } from 'node:http';
import { clickedBefore, journeyHost, liveView, testReport, WS } from './journey-fixtures';

/** The workspace's event stream as the host serves it: a page that connects with no cursor is first sent every retained event again. */
async function events(page: Page, retained: string[], late = 0) {
  const open = new Set<ServerResponse>();
  let seq = 0, connected = 0;
  const frame = (event: string, at: number) => `id: ${at}\nevent: ${event}\ndata: ${JSON.stringify({ v: 1, event, workspace_id: WS, seq: at, data: {} })}\n\n`;
  const old = retained.map(event => frame(event, ++seq)).join('');
  const server = createServer((_request, response) => {
    response.writeHead(200, { 'content-type': 'text/event-stream', 'cache-control': 'no-cache', 'access-control-allow-origin': '*' });
    response.write(old || ': open\n\n'); open.add(response); connected++;
    response.on('close', () => open.delete(response));
  });
  await new Promise<void>(resolve => server.listen(0, '127.0.0.1', resolve));
  const { port } = server.address() as { port: number };
  await page.route(url => url.pathname === `/api/workspaces/${WS}/events`, async route => {
    await new Promise(resolve => setTimeout(resolve, late));
    return route.continue({ url: `http://127.0.0.1:${port}/` }).catch(() => undefined);
  });
  return { open, connections: () => connected, emit(event: string) { const line = frame(event, ++seq); for (const response of open) response.write(line); },
    async close() { server.closeAllConnections(); await new Promise<void>(resolve => server.close(() => resolve())); } };
}

const SLOW: Record<string, number> = { home: 7500, next: 4600, blueprint: 4100, 'designer/review': 3800, quality: 3200 };
const ONCE = ['next', 'designer/review', 'blueprint', 'quality', 'designer/autopilot', 'brain/transcript', 'designer/knowledge', 'designer/page-choice',
  'status', 'spec/current', 'home', 'account/payment', 'purpose', 'designer/live', 'events'];
const RETAINED = ['file_changed', 'gate_update', 'agent_built', 'eval_report', 'spec_current_changed', 'status_changed'];
type Read = { route: string; at: number; end: number | null };

function routeOf(href: string): string | null {
  const url = new URL(href);
  if (!url.pathname.startsWith('/api/') && !url.pathname.startsWith('/v1/')) return null;
  return url.pathname.replace(`/api/workspaces/${WS}/`, '').replace(/^\/api\//, '') + (url.pathname.endsWith('/numbers') ? url.search : '');
}

/** Counts every read, each answered after what it takes a busy host (`slow` 1: as measured on a grown agent). */
async function count(page: Page, slow = 1) {
  const from = Date.now(), reads: Read[] = [];
  page.on('request', request => { const route = request.method() === 'GET' ? routeOf(request.url()) : null; if (route) reads.push({ route, at: Date.now() - from, end: null }); });
  // What the built Studio does: React's StrictMode (development only) mounts everything twice, so each first read would be made twice.
  await page.route('**/src/main.tsx*', async route => {
    const got = await route.fetch();
    return route.fulfill({ response: got, body: (await got.text()).replaceAll('React.StrictMode', 'React.Fragment') });
  });
  await page.route(url => routeOf(url.href) !== null && !url.pathname.endsWith('/events'), async route => {
    const name = routeOf(route.request().url())!;
    const read = [...reads].reverse().find(item => item.route === name && item.end === null);
    await new Promise(resolve => setTimeout(resolve, (SLOW[name] ?? 300) * slow));
    if (read) read.end = Date.now() - from;   // the host is done with it, whether or not the page still waits
    return route.fallback().catch(() => undefined);
  });
  return { reads, now: () => Date.now() - from, of: (route: string, since = 0) => reads.filter(read => read.route === route && read.at >= since).length };
}

/** The reads that began while the host still worked on one of the same route. */
const beside = (reads: Read[]) => reads.filter((read, index) => reads.slice(0, index).some(older => older.route === read.route && (older.end === null || older.end > read.at)))
  .map(read => `${read.route} at ${read.at}`);

function table(name: string, reads: Read[]) {
  if (!process.env.READS_TABLE) return;
  const by = new Map<string, number[]>();
  for (const read of reads) by.set(read.route, [...by.get(read.route) ?? [], read.at]);
  console.log(`\n== ${name}: ${reads.length} reads\n` + [...by].sort((a, b) => b[1].length - a[1].length)
    .map(([route, times]) => `${times.length}  ${route}  ${times.map(ms => (ms / 1000).toFixed(1)).join(' ')}`).join('\n'));
}

/** The Tests report of the build under review: with it the page asks what the platform does about it (the autopilot), under the report's own key. */
async function withReport(page: Page) {
  await page.route(url => url.pathname === `/api/workspaces/${WS}/quality`, route => route.fulfill({ json: testReport('e1', 18) }));
}
async function open(page: Page, tab = 'design') {
  await page.goto(`/workspaces/${WS}/agent/${tab}`, { timeout: 60_000 });
  await expect(page.getByRole('heading', { level: 1 })).toBeVisible({ timeout: 60_000 });
}

test.beforeAll(async ({ browser }) => {   // the dev server's first page is slow: it is made before anything is counted
  test.setTimeout(120_000);
  const page = await browser.newPage();
  await journeyHost(page, 'live');
  await open(page);
  await page.close();
});

for (const step of ['live', 'built'] as const) test(`an idle page (${step}) asks for each thing once`, async ({ page }) => {
  test.setTimeout(60_000);
  await journeyHost(page, step);
  await withReport(page);
  const seen = await count(page);
  // the host is busy with the page's own reads: the event stream is connected late, and brings every retained event after them
  const stream = await events(page, RETAINED, 6000);
  await open(page);
  await expect.poll(() => seen.of('designer/review')).toBeGreaterThan(0);
  await page.waitForTimeout(12_000);
  table(step, seen.reads);
  expect(Object.fromEntries(ONCE.map(route => [route, seen.of(route)]).filter(([, times]) => (times as number) > 1))).toEqual({});
  for (const route of ['next', 'designer/review', 'blueprint', 'quality', 'designer/autopilot', 'brain/transcript', 'home']) expect(seen.of(route), route).toBe(1);
  expect(beside(seen.reads)).toEqual([]);
  // an event that comes later is news, and is read again at once
  const news = seen.now();
  stream.emit('eval_report');
  await expect.poll(() => seen.of('designer/review', news)).toBe(1);
  await expect.poll(() => seen.of('blueprint', news)).toBe(1);
  await stream.close();
});

// The improvement panel opens once the report is in, and shows from the review whether a test runs: it shares the page's one read of it.
test('the Tests page asks for each thing once, also for the parts that open after the report', async ({ page }) => {
  test.setTimeout(60_000);
  await journeyHost(page, 'live');
  await withReport(page);
  await page.route(url => url.pathname === `/api/workspaces/${WS}/improvement`, route => route.fulfill({ json: { improve: { action: 'start_improvement',
    reason: 'The latest self-test ran on the current test set, so this agent can be improved now.' }, weekly_scheduled: false, estimate: null } }));
  const seen = await count(page);
  const stream = await events(page, RETAINED, 6000);
  await open(page, 'quality');
  await expect(page.getByRole('button', { name: 'Start improving', exact: true })).toBeVisible({ timeout: 20_000 });
  await page.waitForTimeout(10_000);
  table('tests page', seen.reads);
  for (const route of ['next', 'designer/review', 'quality', 'improvement', 'home']) expect(seen.of(route), route).toBe(1);
  expect(beside(seen.reads)).toEqual([]);
  await stream.close();
});

// The page that knew an older report read it again as it opened, and once more right after, because the review already named the newer one.
test('the Tests page opened by its tab after a test ended elsewhere reads the report once', async ({ page }) => {
  test.setTimeout(90_000);
  const state = await journeyHost(page, 'live');
  let report = testReport('e1', 18);
  await page.route(url => url.pathname === `/api/workspaces/${WS}/quality`, route => route.fulfill({ json: report }));
  const gates = { evaluation_id: 'e1', report_sha256: 'r'.repeat(64), phase: 'completed', gates: {}, failing: [], eligible: true, accepted_exceptions: [], passed: 18, of: 20 };
  state.review = { ...state.review, test: { state: 'issues', passed: 18, of: 20, failed: 2 }, gates };
  const seen = await count(page, 0.3);
  const stream = await events(page, []);
  await open(page);
  await expect.poll(() => seen.of('quality')).toBe(1);
  await page.waitForTimeout(2000);
  await page.getByRole('link', { name: 'Use your agent', exact: true }).click();
  await page.waitForTimeout(1000);
  report = testReport('e2', 20);
  state.review = { ...state.review, test: { state: 'passed', passed: 20, of: 20, failed: 0 }, gates: { ...gates, evaluation_id: 'e2', passed: 20 } };
  await page.waitForTimeout(17_000);                  // what the page read when it opened is out of date by now
  const tab = seen.now();
  await page.getByRole('link', { name: 'Settings', exact: true }).click();
  await page.getByRole('link', { name: 'Advanced', exact: true }).click();
  await page.locator('a[href$="/advanced/tests"]:visible').first().click();
  await expect(page.getByRole('region', { name: 'Latest report card' })).toContainText('20 of 20', { timeout: 15_000 });
  await page.waitForTimeout(4000);
  table('tests page by its tab', seen.reads);
  expect(seen.of('quality', tab)).toBe(1);
  await stream.close();
});

test('the key cards of a conversation share one read of the saved keys; a save reads them again at once', async ({ page }) => {
  test.setTimeout(60_000);
  const state = await journeyHost(page, 'key');
  const need = (ref: string, service: string) => ({ kind: 'credential_request', id: `run-0:2:${ref}`, need: { service, ref, kind: 'http', scope: 'Read orders' } });
  state.transcript = { session_id: `brain:${WS}`, latest_run_id: 'run-0', messages: [{ role: 'assistant', parts: [need('shop-key', 'Shop')] },
    { role: 'assistant', parts: [need('mail-key', 'Mail')] }] } as unknown as typeof state.transcript;
  let stored: Record<string, unknown>[] = [];
  await page.route(url => url.pathname.startsWith('/api/credentials'), route => {
    if (route.request().method() !== 'PUT') return route.fulfill({ json: { credentials: stored } });
    stored = [{ ref: 'shop-key', kind: 'http', revision: 0, key_id: 'v1', verified_read_only_at: null, destination: null }];
    return route.fulfill({ status: 204 });
  });
  const seen = await count(page, 0.1);
  const stream = await events(page, []);
  await open(page);
  const cards = page.getByLabel('Write-only credential card');
  await expect(cards).toHaveCount(2);
  await expect(cards.getByRole('button', { name: 'Save the key' })).toHaveCount(2);
  await page.waitForTimeout(2000);
  expect(seen.of('credentials')).toBe(1);
  const saved = seen.now();
  await cards.first().getByLabel('Your key').fill('synthetic-saved-key');
  await cards.first().getByRole('button', { name: 'Save the key' }).click();
  await expect(cards.first().getByText('The key is saved.', { exact: true })).toBeVisible();
  expect(seen.of('credentials', saved)).toBe(1);
  await stream.close();
});

for (const before of ['never went live', 'went live once, stopped now', 'live'] as const) test(`while a self-test runs one read follows it; the review and the design are read again when it ends (${before})`, async ({ page }) => {
  test.setTimeout(90_000);
  const state = await journeyHost(page, 'testing');
  if (before !== 'never went live') clickedBefore(state, before === 'live' ? 'live' : 'stopped');
  const running = (done: number) => { state.review = { ...state.review, self_test: { done, total: 40, evaluation_id: 'ev-2' } }; };
  running(3);
  const seen = await count(page);
  const stream = await events(page, RETAINED, 6000);
  await open(page);
  const counting = setInterval(() => running(Math.min(39, Math.round(seen.now() / 1000))), 1000);
  await page.waitForTimeout(30_000);
  clearInterval(counting);
  table(`testing, ${before}`, seen.reads);
  expect(beside(seen.reads)).toEqual([]);
  expect(seen.of('next')).toBeGreaterThanOrEqual(3);
  for (const route of ['designer/review', 'blueprint', 'brain/transcript', 'spec/current', 'status']) expect(seen.of(route), route).toBe(1);
  // the test ends: the poll says so, and what shows its result is read again without a click
  const ended = seen.now();
  state.review = { ...state.review, self_test: null, test: { state: 'passed', passed: 40, of: 40 }, gates: { evaluation_id: 'ev-2', report_sha256: 'r'.repeat(64),
    phase: 'completed', gates: {}, failing: [], eligible: true, accepted_exceptions: [], passed: 40, of: 40 } };
  await expect.poll(() => seen.of('designer/review', ended), { timeout: 20_000 }).toBe(1);
  await expect.poll(() => seen.of('blueprint', ended), { timeout: 20_000 }).toBe(1);
  await expect(page.locator('.selftest-progress')).toHaveCount(0, { timeout: 20_000 });
  expect(beside(seen.reads)).toEqual([]);
  await stream.close();
});

test('a tab nobody looks at asks nothing, and catches up when it is looked at', async ({ page }) => {
  test.setTimeout(60_000);
  await page.addInitScript(() => {
    let hidden = false;
    Object.defineProperty(document, 'visibilityState', { get: () => hidden ? 'hidden' : 'visible' });
    Object.defineProperty(document, 'hidden', { get: () => hidden });
    (window as unknown as { look: (on: boolean) => void }).look = on => { hidden = !on; document.dispatchEvent(new Event('visibilitychange', { bubbles: true })); };
  });
  await journeyHost(page, 'testing');
  const seen = await count(page, 0.1);
  const stream = await events(page, []);
  await open(page);
  await expect.poll(() => seen.of('next')).toBeGreaterThanOrEqual(2);   // it polls while it is looked at
  await page.evaluate(() => (window as unknown as { look: (on: boolean) => void }).look(false));
  await page.waitForTimeout(1000);
  const hidden = seen.now();
  await page.waitForTimeout(17_000);   // longer than every poll of the page
  expect(seen.reads.filter(read => read.at >= hidden).map(read => read.route)).toEqual([]);
  await page.evaluate(() => (window as unknown as { look: (on: boolean) => void }).look(true));
  await expect.poll(() => seen.of('next', hidden), { timeout: 5000 }).toBeGreaterThan(0);
  await stream.close();
});

test('a click on Stop reads what shows it again at once', async ({ page }) => {
  test.setTimeout(60_000);
  const state = await journeyHost(page, 'live');
  await page.route(url => url.pathname === `/api/workspaces/${WS}/designer/live/stop`, route => {
    state.live = liveView({ status: 'stopping' });
    return route.fulfill({ json: state.live });
  });
  const seen = await count(page, 0.1);
  const stream = await events(page, []);
  await open(page, 'use');
  const stop = page.getByRole('button', { name: 'Stop the agent', exact: true });
  await stop.first().click();
  await expect(page.getByRole('dialog')).toBeVisible();
  await page.waitForTimeout(3000);   // the page has read everything it opens with, and nothing moves by itself
  const clicked = seen.now();
  await page.getByRole('dialog').getByRole('button', { name: 'Stop the agent', exact: true }).click();
  for (const route of ['connect', 'home', 'next']) await expect.poll(() => seen.of(route, clicked), { message: route, timeout: 2500 }).toBeGreaterThan(0);
  await stream.close();
});

test('the name, the status line and the conversation do not wait for the agents list or the design', async ({ page }) => {
  test.setTimeout(60_000);
  await journeyHost(page, 'live');
  await open(page);
  await expect(page.getByRole('heading', { level: 1 })).toHaveText('Returns helper');
  // the page is opened again, and the host never answers these two
  await page.route(url => ['/api/home', `/api/workspaces/${WS}/blueprint`].includes(url.pathname), () => undefined);
  await page.reload();
  await expect(page.getByRole('heading', { level: 1 })).toHaveText('Returns helper', { timeout: 15_000 });
  await expect(page.getByText('I will look at your site and your return policy.')).toBeVisible();
  await expect(page.locator('.status-strip')).toContainText('live');
});

// The header, the review card and each part of the page that shows the result learn of the end of a test one after another, and each read the
// report again: three reads within two seconds.
test('the end of a self-test is followed by one read of the report', async ({ page }) => {
  test.setTimeout(90_000);
  const state = await journeyHost(page, 'testing');
  const running = { ...state.review, gates: null, test: { state: 'running' }, self_test: { done: 19, total: 20, checking: true, evaluation_id: 'e2' } } as Record<string, any>;
  state.review = running;
  let report = testReport('e1', 18);
  await page.route(url => url.pathname === `/api/workspaces/${WS}/quality`, route => route.fulfill({ json: report }));
  const seen = await count(page, 0.2);
  const stream = await events(page, []);
  await page.setViewportSize({ width: 1440, height: 900 });
  await page.goto(`/workspaces/${WS}/agent/design?sheet=tests`);
  const card = page.getByRole('region', { name: 'Test report', exact: true });
  await expect(card.locator('strong')).toHaveText('18', { timeout: 20_000 });
  await page.waitForTimeout(3000);
  const end = seen.now();
  report = testReport('e2', 20);
  state.review = { ...running, self_test: null, test: { state: 'passed', passed: 20, of: 20, failed: 0 },
    gates: { evaluation_id: 'e2', report_sha256: 'r'.repeat(64), phase: 'completed', gates: {}, failing: [], eligible: true, accepted_exceptions: [], passed: 20, of: 20, failed: 0 } };
  await expect(card.locator('strong')).toHaveText('20', { timeout: 20_000 });
  await page.waitForTimeout(6000);
  table('the end of a self-test', seen.reads.filter(read => read.at >= end));
  expect(seen.of('quality', end)).toBe(1);
  await stream.close();
});
