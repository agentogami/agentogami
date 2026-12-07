import { expect, test, type Page } from '@playwright/test';
import { mkdirSync } from 'node:fs';
import { join } from 'node:path';
import { journeyHost, WS } from './journey-fixtures';

/** Studio redesign slice 11 (plan 1.1): Settings > Run it yourself and its import card. The loop with a client's own container is
 * a file: downloaded from the container, uploaded here. Nothing is sent to or fetched from the container, and an uploaded file is added to the
 * agent only by the person's click on the card's own button (never by choosing or dropping it). The host is answered at the network edge. */
const root = `/workspaces/${WS}/agent/`;
const HASH = 'a1b2c3d4e5f60718293a4b5c6d7e8f90a1b2c3d4e5f60718293a4b5c6d7e8f90';
const ARCHIVE = 'agentogami-returns-a1b2c3d4e5f6.tar.gz';
const view = (over: Record<string, unknown> = {}) => ({
  configured: true, builder_running: true, status: 'none', reason: null, step: null, version: HASH, current: true,
  name: null, bytes: null, sha256: null, built_at: null, can_build: true, ...over });
const ready = view({ status: 'ready', name: ARCHIVE, bytes: 157_021_120, sha256: 'd5f6f69697977aec' + 'a'.repeat(48), built_at: '2026-11-29T15:34:44+00:00', can_build: false });
const off = view({ configured: false, builder_running: false, status: 'off', can_build: false });

const line = (id: string, over: Record<string, unknown> = {}) => JSON.stringify({
  format: 'agentogami.raised_answer', version: 1, id, question: `Question ${id}?`, answer: `Answer ${id}.`, rating: 'flag', ...over });
const file = [line('run_41', { right_answer: 'Yes: order two days ahead.' }), line('run_38', { rating: 'down' }), line('run_30', { right_answer: 'Friday to Sunday.' })].join('\n') + '\n';
const upload = (name = 'raised-answers-2026-11-29.jsonl', text = file) => ({ name, mimeType: 'application/x-ndjson', buffer: Buffer.from(text) });
const IMPORT_PATH = `/api/workspaces/${WS}/conversations/raised-file`;

async function host(page: Page, download: Record<string, unknown>, answer: { status: number; json: unknown } = { status: 201, json: { status: 'imported', imported: 3, raised: 2, already: 0 } }) {
  const state = await journeyHost(page, 'live');
  const seen = { imports: [] as unknown[], downloads: [] as string[], other: [] as string[] };
  await page.route(`**/api/workspaces/${WS}/designer/download**`, route => { seen.downloads.push(`${route.request().method()} ${new URL(route.request().url()).pathname}`); return route.fulfill({ json: download }); });
  await page.route(`**${IMPORT_PATH}`, route => { seen.imports.push(route.request().postDataJSON()); return route.fulfill(answer); });
  page.on('request', request => { if (request.method() !== 'GET' && !request.url().includes('raised-file')) seen.other.push(`${request.method()} ${new URL(request.url()).pathname}`); });
  return { state, seen };
}
const block = (page: Page) => page.getByRole('region', { name: 'Run it yourself', exact: true });
const blockAny = (page: Page) => page.locator('section.live-channels').last();   // the download block, in any language (it follows the website panel)
const card = (page: Page) => page.getByRole('region', { name: 'Import from your container', exact: true });

test('Run it yourself, off on this server: plain words, no button, no import card, nothing sent', async ({ page }) => {
  const { seen } = await host(page, off);
  await page.goto(`${root}settings`);
  await expect(block(page)).toContainText('not offered on this server yet');
  await expect(block(page).getByRole('button')).toHaveCount(0);
  await expect(card(page)).toHaveCount(0);
  await expect(block(page).getByRole('status')).toContainText('Not available');
  expect(new Set(seen.downloads)).toEqual(new Set(['GET /api/workspaces/' + WS + '/designer/download']));   // only ever read
  expect(seen.imports).toEqual([]);
});

test('on: the person takes the file away, then brings the flagged answers back as a file, added only by a click on the card', async ({ page }) => {
  const { seen } = await host(page, ready);
  await page.goto(`${root}settings`);
  await expect(block(page)).toContainText(ARCHIVE);
  await expect(block(page)).toContainText('own provider key or a local model');      // the plan's one sentence on the model
  await expect(block(page)).toContainText('Nothing is sent back here');                // the owner's rule: the container never connects
  await expect(card(page)).toBeVisible();
  await expect(card(page).getByRole('button', { name: 'Add these answers' })).toHaveCount(0);   // nothing chosen yet

  // choosing a file only reads it here: it says what it holds, and sends nothing
  await card(page).locator('input[type="file"]').setInputFiles(upload());
  await expect(card(page).getByRole('status')).toContainText('Flagged answers in this file: 3');
  await expect(card(page).getByRole('status')).toContainText('With your right answer: 2');
  await page.waitForTimeout(400);
  expect(seen.imports, 'a chosen file is not added').toEqual([]);

  // choosing another file replaces the first and still sends nothing
  await card(page).locator('input[type="file"]').setInputFiles(upload('two.jsonl', line('run_9')));
  await expect(card(page).getByRole('status')).toContainText('Flagged answers in this file: 1');
  await expect(card(page).getByRole('status')).toContainText('With your right answer: 0');
  expect(seen.imports).toEqual([]);

  await card(page).locator('input[type="file"]').setInputFiles(upload());
  await expect(card(page).getByRole('status')).toContainText('Flagged answers in this file: 3');
  await card(page).getByRole('button', { name: 'Add these answers' }).click();
  await expect(card(page).getByRole('status')).toContainText('3 answers added for review, 2 with your right answer');
  expect(seen.imports).toEqual([{ content: file }]);                                   // whole, once, on the click
  await expect(card(page).getByRole('button', { name: 'Add these answers' })).toHaveCount(0);   // a second click is not offered
  expect(seen.other, 'nothing else is written, and nothing goes to the designer').toEqual([]);
});

test('attack: a dropped file is only read; a wrong file offers no button; the page never adds a file by itself', async ({ page }) => {
  const { seen } = await host(page, ready);
  await page.goto(`${root}settings`);
  await expect(card(page)).toBeVisible();
  const data = await page.evaluateHandle(text => { const transfer = new DataTransfer(); transfer.items.add(new File([text], 'dropped.jsonl', { type: 'application/x-ndjson' })); return transfer; }, file);
  await card(page).locator('.import-card-drop').dispatchEvent('drop', { dataTransfer: data });
  await expect(card(page).getByRole('status')).toContainText('Flagged answers in this file: 3');
  expect(seen.imports, 'a drop is not a click').toEqual([]);

  // a file out of the shape: said in plain words with its line, and no button to add it
  await card(page).locator('input[type="file"]').setInputFiles(upload('x.jsonl', `${line('a')}\n{"hello": "world"}\n`));
  await expect(card(page).getByRole('alert')).toContainText('Line 2 of this file is not a flagged answer, so nothing was added');
  await expect(card(page).getByRole('button', { name: 'Add these answers' })).toHaveCount(0);
  await card(page).locator('input[type="file"]').setInputFiles(upload('notes.txt', 'just some words'));
  await expect(card(page).getByRole('alert')).toContainText('Line 1');
  await card(page).locator('input[type="file"]').setInputFiles(upload('big.jsonl', 'a'.repeat(1_000_001)));
  await expect(card(page).getByRole('alert')).toContainText('larger than 1 MB');
  await card(page).locator('input[type="file"]').setInputFiles(upload('empty.jsonl', ''));
  await expect(card(page).getByRole('alert')).toContainText('not a flagged-answers file');
  await page.reload();
  await expect(card(page)).toBeVisible({ timeout: 20_000 });
  await page.waitForTimeout(400);
  expect(seen.imports).toEqual([]);
  expect(seen.other).toEqual([]);
});

test('a file the host refuses or already has says so', async ({ page }) => {
  let answer = { status: 422, json: { detail: 'line 2 is not a raised answer (format)', line: 2 } as unknown };
  const { seen } = await host(page, ready);
  await page.route(`**${IMPORT_PATH}`, route => { seen.imports.push(route.request().postDataJSON()); return route.fulfill(answer); });
  await page.goto(`${root}settings`);
  await card(page).locator('input[type="file"]').setInputFiles(upload());
  await card(page).getByRole('button', { name: 'Add these answers' }).click();
  await expect(card(page).getByRole('alert')).toContainText('Line 2 of this file is not a flagged answer');
  answer = { status: 201, json: { status: 'imported', imported: 0, raised: 0, already: 3 } };
  await card(page).locator('input[type="file"]').setInputFiles(upload());
  await card(page).getByRole('button', { name: 'Add these answers' }).click();
  await expect(card(page).getByRole('status')).toContainText('already added. Nothing changed');
  answer = { status: 403, json: { detail: 'staff only' } };
  await card(page).locator('input[type="file"]').setInputFiles(upload());
  await card(page).getByRole('button', { name: 'Add these answers' }).click();
  await expect(card(page).getByRole('alert')).toContainText('Only your team');
  expect(seen.imports).toHaveLength(3);
});

test('the other states say plainly where they are: building, failed, ready, unreadable', async ({ page }) => {
  const { seen } = await host(page, view({ status: 'building', step: 'building the image', can_build: false }));
  await page.goto(`${root}settings`);
  await expect(block(page).getByRole('status')).toContainText('Building');
  await expect(card(page)).toBeVisible();                                              // the switch is on: the import card is there
  await page.route(`**/api/workspaces/${WS}/designer/download**`, route => route.fulfill({ status: 500, json: { detail: 'no' } }));
  await page.reload();
  await expect(block(page).getByRole('alert')).toContainText('could not read');
  await expect(card(page)).toHaveCount(0);                                             // unknown is not "on"
  expect(seen.imports).toEqual([]);
});

test('Conversations: with a download built and nothing yet to read, the empty state says the conversations stay on the person\'s server', async ({ page }) => {
  const { seen } = await host(page, ready);
  await page.route(`**/api/workspaces/${WS}/conversations?**`, route => route.fulfill({ json: { items: [], next_cursor: null, live: { state: 'unavailable', reason: 'not_live', message: 'x' }, test: { state: 'ok' } } }));
  await page.route(`**/api/workspaces/${WS}/conversations`, route => route.fulfill({ json: { items: [], next_cursor: null, live: { state: 'unavailable', reason: 'not_live', message: 'x' }, test: { state: 'ok' } } }));
  await page.goto(`${root}conversations`);
  const tab = page.getByRole('region', { name: 'Conversations', exact: true });
  await expect(tab).toContainText('its conversations stay there');
  await expect(tab.getByRole('region', { name: 'Import from your container' })).toBeVisible();   // the same card as in Settings
  expect(seen.imports).toEqual([]);
});

test('the block fits a phone in both themes and in Persian; screenshots when SHOT_DIR is set', async ({ page }) => {
  const { seen } = await host(page, ready);
  const dir = process.env.SHOT_DIR;
  if (dir) mkdirSync(dir, { recursive: true });
  test.setTimeout(240_000);
  for (const language of ['en', 'fa'] as const) for (const theme of ['light', 'dark'] as const) for (const [width, height] of [[1440, 900], [390, 844]] as const) {
    await page.addInitScript(([lang, mode]) => { localStorage.setItem('agentogami_studio_language', lang); localStorage.setItem('agentogami_theme', mode); }, [language, theme]);
    await page.emulateMedia({ colorScheme: theme });
    await page.setViewportSize({ width, height });
    for (const [stateName, answer] of [['off', off], ['ready', ready], ['building', view({ status: 'building', step: 'building the image', can_build: false })], ['none', view()]] as const) {
      await page.unroute(`**/api/workspaces/${WS}/designer/download**`).catch(() => undefined);
      await page.route(`**/api/workspaces/${WS}/designer/download**`, route => route.fulfill({ json: answer }));
      await page.goto(`${root}settings`);
      await expect(blockAny(page), `${language} ${theme} ${width} ${stateName}: ${(await page.locator('body').innerText()).slice(0, 300)}`).toBeVisible({ timeout: 15_000 });
      if (stateName === 'ready') {
        await page.locator('.import-card input[type="file"]').setInputFiles(upload());
        await expect(page.locator('.import-card-status')).toBeVisible();
        if (dir) await page.locator('.import-card').screenshot({ path: join(dir, `import-card-${language}-${width}-${theme}.png`) });
      }
      expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1), `${language} ${theme} ${width} ${stateName}: no sideways scroll`).toBe(true);
      if (language === 'fa') await expect(page.locator('html')).toHaveAttribute('dir', 'rtl');
      if (dir) await blockAny(page).scrollIntoViewIfNeeded().then(() => page.screenshot({ path: join(dir, `container-${stateName}-${language}-${width}-${theme}.png`), fullPage: width === 390 }));
    }
  }
  expect(seen.imports).toEqual([]);
});
