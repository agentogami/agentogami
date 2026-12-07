import { expect, test, type Page } from '@playwright/test';
import { mkdirSync } from 'node:fs';
import { join } from 'node:path';
import { journeyHost, WS } from './journey-fixtures';
import { nextOf } from './next-fixture';

/** Studio redesign slice 6: the strip reads where things stand in one read (`GET …/next`), and the conversation keeps a record line
 * for each thing the platform recorded, from the host's records and never from anyone's words. */
const design = `/workspaces/${WS}/agent/design`;
const strip = (page: Page) => page.getByRole('region', { name: 'Where things stand' });
const AT = '2026-11-29T09:05:00+00:00';
const line = (id: string, record: string, over: Record<string, unknown> = {}) =>
  ({ role: 'assistant', parts: [{ kind: 'record', id, record, at: AT, version: null, count: null, ...over }] });

test('the strip says what the one read says, and asks it again when the person sends a message', async ({ page }) => {
  const state = await journeyHost(page, 'quiet');
  const reads: string[] = [];
  page.on('request', request => { if (new URL(request.url()).pathname === `/api/workspaces/${WS}/next`) reads.push(request.url()); });
  // the other reads say "quiet"; only `/next` says a key waits: the strip follows `/next`
  await page.route(url => url.pathname === `/api/workspaces/${WS}/next`, route => route.fulfill({ json: nextOf(WS, {
    review: { ...(state.review as Record<string, unknown>), sources: [{ key: 'shop-key', kind: 'connection', state: 'pending', service: 'Shop' }] },
    run: { ...state.run, run_id: state.runId } }) }));
  await page.goto(design);
  await expect(strip(page).locator('.status-strip-line')).toHaveText(/It needs the key for Shop/);
  const before = reads.length;
  const box = page.getByRole('textbox', { name: 'Message your designer' });
  await box.fill('Use the return policy page too.');
  await box.press('Enter');
  await expect.poll(() => reads.length, { message: 'a new turn asks where things stand again' }).toBeGreaterThan(before);
});

test('record lines sit in the thread where they happened, and a line of an unknown kind is not shown', async ({ page }) => {
  const state = await journeyHost(page, 'live');
  const transcript = state.transcript as { messages: unknown[] };
  state.transcript = { ...transcript, messages: [...transcript.messages.slice(0, 1), line('record:read:j1', 'pages_read', { count: 18 }),
    ...transcript.messages.slice(1), line('record:ev_1', 'go_live', { version: 1 }), line('record:ev_x', 'approved_by_designer', { version: 1 }),
    line('record:read:j0', 'pages_read')] };
  await page.goto(design);
  const notes = page.locator('.studio-record');
  await expect(notes).toHaveCount(2);
  await expect(notes.nth(0)).toContainText('18 pages read');
  await expect(notes.nth(1)).toContainText('You put version 1 live');
  await expect(notes.nth(1)).toHaveAttribute('aria-label', 'Recorded by the platform: You put version 1 live');
  const order = await page.locator('.studio-msg, .studio-record').evaluateAll(items => items.map(item => item.textContent ?? ''));
  expect(order.findIndex(text => text.includes('18 pages read'))).toBeGreaterThan(order.findIndex(text => text.includes('Help my customers')));
  expect(order.findIndex(text => text.includes('18 pages read'))).toBeLessThan(order.findIndex(text => text.includes('I will look at your site')));
  await expect(page.getByText('approved_by_designer')).toHaveCount(0);
});

test('record lines in both themes, on a phone and in Persian', async ({ page }) => {
  const dir = process.env.SHOT_DIR;
  if (!dir) test.skip();
  mkdirSync(dir!, { recursive: true });
  const state = await journeyHost(page, 'live');
  const transcript = state.transcript as { messages: unknown[] };
  state.transcript = { ...transcript, messages: [...transcript.messages, line('record:read:j1', 'pages_read', { count: 18 }),
    line('record:ev_1', 'go_live', { version: 1 }), line('record:ev_2', 'stop', { version: 1 })] };
  for (const theme of ['dark', 'light'] as const) for (const [width, height] of [[1440, 900], [390, 844]] as const) {
    await page.addInitScript(value => { localStorage.setItem('agentogami_theme', value); }, theme);
    await page.emulateMedia({ colorScheme: theme });
    await page.setViewportSize({ width, height });
    await page.goto(design);
    await expect(page.locator('.studio-record')).toHaveCount(3);
    await page.waitForTimeout(600);
    await page.screenshot({ path: join(dir!, `record-lines-${width}-${theme}.png`) });
  }
  await page.addInitScript(() => { localStorage.setItem('agentogami_studio_language', 'fa'); });
  await page.goto(design);
  await expect(page.locator('.studio-record').nth(1)).toContainText('نسخهٔ ۱ را فعال کردید');
  await page.screenshot({ path: join(dir!, 'record-lines-1440-fa.png') });
});
