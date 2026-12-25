import { writeFileSync } from 'node:fs';
import { createServer } from 'node:http';
import { expect, test, type Page } from '@playwright/test';
import { extraWorkspaceJson, isPageChoice, NO_SITE_MAP } from './api-fixtures';
import { viewAs } from './view-as';

// Quick win 4 (UI review 2026-11-29): the Chat | Work switch is an Advanced-view control, so these journeys start in Advanced.
test.beforeEach(async ({ page }) => { await viewAs(page, 'advanced'); });

const wid = 'ws_123456789abc';
const finished = { run_id: 'saved-turn', status: 'completed', output: 'Saved answer.', partial: null,
  limit_reason: null, verification_status: 'not_requested', pending_approvals: [], unresolved_operations: [],
  usage: { settled: { amount: 80, currency: 'USD' }, held: { amount: 0, currency: 'USD' } } };
async function paste(page: Page, text: string) {
  return page.getByRole('textbox', { name: 'Message Brain' }).evaluate((element, value) => {
    const clipboardData = new DataTransfer(); clipboardData.setData('text/plain', value);
    const event = new ClipboardEvent('paste', { clipboardData, bubbles: true, cancelable: true });
    element.dispatchEvent(event); return event.defaultPrevented;
  }, text);
}
async function shell(page: Page) {
  await page.route('**/v1/**', route => route.fulfill({ json: { pending: [], agents: [], workspaces: [], choices: [], messages: [] } }));
  await page.route('**/api/inbox', route => route.fulfill({ json: { count: 0, approvals: [], questions: [] } }));
  await page.route('**/api/workspaces/**', route => {
    const path = new URL(route.request().url()).pathname;
    if (isPageChoice(path)) return route.fulfill(NO_SITE_MAP);
    const extra = extraWorkspaceJson(path, wid);
    if (extra !== undefined) return route.fulfill({ json: extra });
    if (path.endsWith('/files/design/proposed-spec.json')) return route.fulfill({ status: 404, json: { error: 'No proposal' } });
    return route.fulfill({ json: path.endsWith('/brain/transcript') ? { session_id: `brain:${wid}`, latest_run_id: null, messages: [] }
      : path.endsWith('/mode') ? { session_id: `brain:${wid}`, selected_mode: 'chat', updated_at: null }
      : path.endsWith('/composition') ? { report: { ok: false, refusals: [], composition: null, validation: null } }
      : { workspace_id: wid, client_agent_id: 'saved-agent' } });
  });
}

test('T05.36 Studio large paste uploads without running, shows catalog, and snapshots refs on an uncertain retry', async ({ page }) => {
  await shell(page);
  const uploads: string[] = [];
  const starts: unknown[] = [];
  await page.route('**/api/sessions/*/attachments', route => {
    uploads.push(route.request().postData() || '');
    expect(route.request().headers()['content-type']).toContain('multipart/form-data; boundary=');
    return route.fulfill({ status: 201, json: [{ artifact_ref: 'a'.repeat(32), name: 'Pasted content.txt', tokens: 1250 }] });
  });
  await page.route('**/api/sessions/*/runs', route => {
    starts.push(route.request().postDataJSON());
    return route.abort('failed');
  });
  await page.goto(`/workspaces/${wid}/studio`);
  const box = page.getByRole('textbox', { name: 'Message Brain' });
  await expect(page.getByRole('button', { name: 'Attach files', exact: true })).toBeVisible();
  await box.evaluate((element, text) => {
    const clipboardData = new DataTransfer(); clipboardData.setData('text/plain', text);
    element.dispatchEvent(new ClipboardEvent('paste', { clipboardData, bubbles: true, cancelable: true }));
  }, 'p'.repeat(5000));
  await expect(page.getByText('Pasted content.txt · 1250 tokens', { exact: true })).toBeVisible();
  expect(uploads).toHaveLength(1); expect(uploads[0]).toContain('p'.repeat(5000)); expect(starts).toEqual([]);
  await expect(box).toHaveValue('');
  await box.fill('Read this pasted document.');
  await page.getByRole('button', { name: 'Send', exact: true }).click();
  await expect(page.getByRole('button', { name: 'Retry sending', exact: true })).toBeVisible();
  await page.getByRole('button', { name: 'Remove Pasted content.txt' }).click();
  await box.fill('Edited draft for a later message.');
  await page.getByRole('button', { name: 'Retry sending', exact: true }).click();
  await expect.poll(() => starts.length).toBe(2);
  expect(starts[0]).toEqual(starts[1]);
  expect(starts[0]).toMatchObject({ input: 'Read this pasted document.', attachment_refs: ['a'.repeat(32)] });
});

test('T05.36 unavailable canonical history explains refused large paste and allows explicit retry after recovery', async ({ page }) => {
  await shell(page);
  let available = false;
  await page.route('**/api/workspaces/*/brain/transcript', route => route.fulfill(available
    ? { json: { session_id: `brain:${wid}`, latest_run_id: null, messages: [] } }
    : { status: 503, json: { error: 'unavailable' } }));
  const uploads: string[] = [];
  const starts: string[] = [];
  await page.route('**/api/sessions/*/attachments', route => {
    uploads.push(route.request().postData() || '');
    return route.fulfill({ status: 201, json: [{ artifact_ref: 'a'.repeat(32), name: 'Pasted content.txt', tokens: 1000 }] });
  });
  page.on('request', request => { if (request.method() === 'POST' && request.url().endsWith('/runs')) starts.push(request.url()); });
  await page.goto(`/workspaces/${wid}/studio`);
  await expect(page.getByText('Design conversation unavailable', { exact: true })).toBeVisible();
  await expect(page.getByRole('button', { name: 'Attach files', exact: true })).toBeDisabled();
  const box = page.getByRole('textbox', { name: 'Message Brain' });
  await expect(box).toBeEditable();
  await box.fill('Preserved draft: ');
  expect(await paste(page, 'p'.repeat(4000))).toBe(true);
  await expect(page.getByLabel('Message attachments').getByRole('alert')).toHaveText(
    'Pasted content was not attached. Wait for the conversation to finish loading or retry loading it, then paste again.');
  await expect(box).toHaveValue('Preserved draft: ');
  await expect(page.getByRole('list', { name: 'Attached files' })).toHaveCount(0);
  expect(uploads).toEqual([]); expect(starts).toEqual([]);
  available = true;
  await page.getByRole('button', { name: 'Retry loading conversation', exact: true }).click();
  await expect(page.getByRole('button', { name: 'Attach files', exact: true })).toBeEnabled();
  // Recovery alone must not replay the refused paste into any context.
  expect(uploads).toEqual([]);
  expect(await paste(page, 'p'.repeat(4000))).toBe(true);
  await expect(page.getByText('Pasted content.txt · 1000 tokens', { exact: true })).toBeVisible();
  await expect(page.getByLabel('Message attachments').getByRole('alert')).toHaveCount(0);
  expect(uploads).toHaveLength(1); expect(uploads[0]).toContain('p'.repeat(4000)); expect(starts).toEqual([]);
  await expect(box).toHaveValue('Preserved draft: ');
});

test('T05.36 upload acknowledgement consumes only its original draft entries after same-file deduplication', async ({ page }) => {
  await shell(page);
  await page.route('**/api/workspaces/*/brain/runs/*', route => route.fulfill({ json: finished }));
  await page.route('**/api/sessions/*/attachments', route => route.fulfill({ status: 201,
    json: [{ artifact_ref: 'a'.repeat(32), name: 'Pasted content.txt', tokens: 1000 }] }));
  let release: (() => void) | undefined;
  await page.route('**/api/sessions/*/runs', async route => {
    await new Promise<void>(resolve => { release = resolve; });
    return route.fulfill({ status: 202, json: { run_id: 'saved-turn' } });
  });
  await page.goto(`/workspaces/${wid}/studio`);
  await expect(page.getByRole('button', { name: 'Attach files', exact: true })).toBeEnabled();
  await paste(page, 'p'.repeat(4000));
  await expect(page.getByRole('button', { name: 'Remove Pasted content.txt' })).toHaveCount(1);
  await page.getByRole('textbox', { name: 'Message Brain' }).fill('Original message');
  await page.getByRole('button', { name: 'Send', exact: true }).click();
  await expect.poll(() => Boolean(release)).toBe(true);
  await paste(page, 'p'.repeat(4000));
  await expect(page.getByRole('button', { name: 'Remove Pasted content.txt' })).toHaveCount(2);
  release!();
  await expect(page.getByText('Saved answer.', { exact: true })).toBeVisible();
  await expect(page.getByRole('button', { name: 'Remove Pasted content.txt' })).toHaveCount(1);
});

test('T05.36 paste boundary, total batch limit, removal, safe names and conversion errors', async ({ page }) => {
  await shell(page);
  let count = 0;
  await page.route('**/api/sessions/*/attachments', route => {
    count++;
    // one file per request: the first three requests are the three files, the fourth is the scanned PDF
    const i = count - 1;
    return route.fulfill(count <= 3 ? { status: 201, json: [{ artifact_ref: String(i).repeat(32),
      name: i ? `notes-${i}.txt` : '<img src=x onerror=alert(1)>.txt', tokens: 20 }] }
      : { status: 422, json: { detail: "PDF contains no extractable text and is probably scanned. This version can't read it." } });
  });
  await page.goto(`/workspaces/${wid}/studio`);
  await expect(page.getByRole('button', { name: 'Attach files', exact: true })).toBeEnabled();
  expect(await paste(page, 'x'.repeat(3000))).toBe(false);
  expect(count).toBe(0);
  const input = page.getByLabel('Choose attachment files');
  await input.setInputFiles([0, 1, 2].map(i => ({ name: `notes-${i}.txt`, mimeType: 'text/plain', buffer: Buffer.from('Document text.') })));
  await expect(page.getByText('<img src=x onerror=alert(1)>.txt · 20 tokens', { exact: true })).toBeVisible();
  await expect(page.getByRole('img')).toHaveCount(0);
  await input.setInputFiles([0, 1].map(i => ({ name: `more-${i}.txt`, mimeType: 'text/plain', buffer: Buffer.from('More text.') })));
  await expect(page.getByRole('alert')).toHaveText('Attach at most 4 files per message.'); expect(count).toBe(3);
  await page.getByRole('button', { name: 'Remove notes-1.txt', exact: true }).click();
  await input.setInputFiles({ name: 'scan.pdf', mimeType: 'application/pdf', buffer: Buffer.from('PDF fixture') });
  await expect(page.getByRole('alert')).toContainText("probably scanned. This version can't read it.");
  expect(count).toBe(4);
});

async function limitsAre(page: Page, maxFiles: number | null) {
  await page.route('**/api/attachments/limits', route => maxFiles === null
    ? route.fulfill({ status: 500, json: { error: 'unavailable' } })
    : route.fulfill({ json: { max_files: maxFiles, max_file_bytes: 25 * 1024 * 1024 } }));
}
const files = (count: number, prefix = 'doc') => Array.from({ length: count }, (_, i) => ({
  name: `${prefix}-${i}.txt`, mimeType: 'text/plain', buffer: Buffer.from(`Document ${i}.`) }));
const catalogsOf = (route: { request(): { postDataBuffer(): Buffer | null } }) => {
  const names = [...(route.request().postDataBuffer()?.toString('latin1') || '').matchAll(/filename="([^"]+)"/g)].map(match => match[1]);
  return names.map(name => ({ artifact_ref: Buffer.from(name).toString('hex').padStart(32, '0').slice(-32), name, tokens: 5 }));
};

test('an admin or a paid account (the host says 8) sees 8 in the hint, attaches 8 files and is refused the 9th with the real number', async ({ page }) => {
  await shell(page);
  await limitsAre(page, 8);
  await page.route('**/api/sessions/*/attachments', route => route.fulfill({ status: 201, json: catalogsOf(route) }));
  await page.goto(`/workspaces/${wid}/studio`);
  await expect(page.getByText('Up to 8 files · 25 MiB each', { exact: true })).toBeVisible();
  const clip = page.getByRole('button', { name: 'Attach files', exact: true });
  await expect(clip).toHaveAccessibleDescription(/Up to 8 files/);
  const input = page.getByLabel('Choose attachment files');
  await input.setInputFiles(files(8));
  await expect(page.getByRole('list', { name: 'Attached files' }).getByRole('listitem')).toHaveCount(8);
  await input.setInputFiles(files(1, 'ninth'));
  await expect(page.getByRole('alert')).toHaveText('Attach at most 8 files per message.');
  await expect(page.getByRole('list', { name: 'Attached files' }).getByRole('listitem')).toHaveCount(8);
});

test('everyone else (the host says 4, or cannot say) sees 4 and is refused a 5th file in the browser too', async ({ page }) => {
  for (const given of [4, null]) {
    await page.unrouteAll();
    await shell(page);
    await limitsAre(page, given);
    await page.route('**/api/sessions/*/attachments', route => route.fulfill({ status: 201, json: catalogsOf(route) }));
    await page.goto(`/workspaces/${wid}/studio`);
    await expect(page.getByText('Up to 4 files · 25 MiB each', { exact: true })).toBeVisible();
    await page.getByLabel('Choose attachment files').setInputFiles(files(5));
    await expect(page.getByRole('alert')).toHaveText('Attach at most 4 files per message.');
    await expect(page.getByRole('list', { name: 'Attached files' })).toHaveCount(0);
  }
});

test('a limit the host sends that is not a sane number never widens the default 4', async ({ page }) => {
  await shell(page);
  await page.route('**/api/attachments/limits', route => route.fulfill({ json: { max_files: 100000, max_file_bytes: 1 } }));
  await page.goto(`/workspaces/${wid}/studio`);
  await expect(page.getByText('Up to 4 files · 25 MiB each', { exact: true })).toBeVisible();
});

test('every file goes up in its own request, in order, never together: one 25 MiB file is one request, and four are four', async ({ page }) => {
  await shell(page);
  await limitsAre(page, 8);
  const requests: string[][] = [];
  await page.route('**/api/sessions/*/attachments', route => {
    const catalogs = catalogsOf(route); requests.push(catalogs.map(item => item.name));
    return route.fulfill({ status: 201, json: catalogs });
  });
  await page.goto(`/workspaces/${wid}/studio`);
  await expect(page.getByText('Up to 8 files · 25 MiB each', { exact: true })).toBeVisible();
  // Conversion runs inside the upload request (and Cloudflare cuts a request at 100 s), so a request never holds more than one file.
  // A buffer over 50 MB cannot be given to the file input, so each 25 MiB file is written to the test's output folder.
  const big = (name: string) => { const path = test.info().outputPath(name); writeFileSync(path, Buffer.alloc(25 * 1024 * 1024, 'a')); return path; };
  await page.getByLabel('Choose attachment files').setInputFiles([big('one.txt')]);
  await expect(page.getByRole('button', { name: 'Remove one.txt' })).toBeVisible();
  expect(requests).toEqual([['one.txt']]);
  await page.getByLabel('Choose attachment files').setInputFiles(files(3, 'small'));
  await expect(page.getByRole('list', { name: 'Attached files' }).getByRole('listitem')).toHaveCount(4);
  expect(requests).toEqual([['one.txt'], ['small-0.txt'], ['small-1.txt'], ['small-2.txt']]);
});

test('a 429 with Retry-After is asked again after that many seconds, and a host that stays busy for 30 s is told plainly with nothing attached', async ({ page }) => {
  await page.clock.install();
  await shell(page);
  const calls: number[] = [];
  let busyAlways = false;
  await page.route('**/api/sessions/*/attachments', route => {
    calls.push(Date.now());
    if (busyAlways || calls.length === 1) {
      return route.fulfill({ status: 429, headers: { 'Retry-After': '10' }, json: { detail: 'Another upload is in progress. Try again in a moment.' } });
    }
    return route.fulfill({ status: 201, json: catalogsOf(route) });
  });
  await page.goto(`/workspaces/${wid}/studio`);
  await expect(page.getByRole('button', { name: 'Attach files', exact: true })).toBeEnabled();
  const input = page.getByLabel('Choose attachment files');
  await input.setInputFiles(files(1, 'first'));
  await expect.poll(() => calls.length).toBe(1);
  await page.waitForTimeout(600);
  expect(calls, 'the retry waits for Retry-After (the page clock is stopped)').toHaveLength(1);
  await page.clock.fastForward(10_000);
  await expect(page.getByRole('button', { name: 'Remove first-0.txt' })).toBeVisible();
  expect(calls).toHaveLength(2);
  busyAlways = true; calls.length = 0;
  await input.setInputFiles(files(1, 'second'));
  for (let step = 0; step < 4; step++) { await expect.poll(() => calls.length).toBe(step + 1); await page.clock.fastForward(10_000); }
  await expect(page.getByRole('alert')).toHaveText('Another upload is in progress. Try again in a moment.');
  expect(calls).toHaveLength(4);   // 0 s, 10 s, 20 s, 30 s, and no fifth
  await expect(page.getByRole('button', { name: 'Remove second-0.txt' })).toHaveCount(0);
});

test('uploads from one tab never overlap: the composer and a paste add at once and the host sees one request at a time', async ({ page }) => {
  await shell(page);
  let running = 0, most = 0;
  const order: string[] = [];
  await page.route('**/api/sessions/*/attachments', async route => {
    running++; most = Math.max(most, running);
    const items = catalogsOf(route); order.push(...items.map(item => item.name));
    await new Promise(resolve => setTimeout(resolve, 300));
    running--;
    return route.fulfill({ status: 201, json: items });
  });
  await page.goto(`/workspaces/${wid}/studio`);
  await expect(page.getByRole('button', { name: 'Attach files', exact: true })).toBeEnabled();
  await page.getByLabel('Choose attachment files').setInputFiles(files(2, 'chosen'));
  await paste(page, 'p'.repeat(4000));          // the paperclip is off while the first adds run, a large paste is still taken, after them
  await expect(page.getByRole('status').filter({ hasText: 'Uploading attachments' })).toHaveCount(0);
  await expect(page.getByRole('list', { name: 'Attached files' }).getByRole('listitem')).toHaveCount(3);
  expect(most).toBe(1);
  expect(order).toEqual(['chosen-0.txt', 'chosen-1.txt', 'Pasted content.txt']);
});

// --- "Add to my agent's knowledge" under the attached files (design chat only) ---------------------------------------------------------

async function knowledgeChat(page: Page, available: boolean, sources: unknown[] = [], parallel = 0) {
  await shell(page);
  await limitsAre(page, 8);
  await page.route('**/api/workspaces/*/designer/knowledge', route => route.fulfill({ json: { workspace_id: wid, index: 'client-knowledge', available, jobs: [], sources } }));
  await page.route('**/api/workspaces/*/brain/runs/*', route => route.fulfill({ json: finished }));
  const log: { kind: 'start' | 'select'; body: Record<string, unknown> }[] = [];
  await page.route('**/api/sessions/*/attachments', route => route.fulfill({ status: 201, json: catalogsOf(route) }));
  await page.route('**/api/sessions/*/runs', route => { log.push({ kind: 'start', body: route.request().postDataJSON() }); return route.fulfill({ status: 202, json: { run_id: 'run-k' } }); });
  // With `parallel`, a selection is answered only once that many have ARRIVED: one-by-one posting would never get there.
  let arrived = 0; let open: () => void = () => {}; const together = new Promise<void>(resolve => { open = resolve; });
  await page.route('**/api/knowledge/selections/documents', async route => {
    log.push({ kind: 'select', body: route.request().postDataJSON() });
    if (parallel > 0) { arrived += 1; if (arrived >= parallel) open(); await together; }
    return route.fulfill({ json: { job_id: 'b'.repeat(32) } });
  });
  return log;
}
const refFor = (name: string) => Buffer.from(name).toString('hex').padStart(32, '0').slice(-32);
const TICK = "Add to my agent's knowledge";

test('eight attached documents, ticked by default: the run starts with the plural sentence, THEN eight selections (in flight together) name that run', async ({ page }) => {
  const log = await knowledgeChat(page, true, [], 8);
  await page.goto(`/workspaces/${wid}/studio`);
  await expect(page.getByRole('button', { name: 'Attach files', exact: true })).toBeEnabled();
  await expect(page.getByText('Up to 8 files · 25 MiB each', { exact: true })).toBeVisible();
  await page.getByLabel('Choose attachment files').setInputFiles(files(8, 'doc'));
  const tick = page.getByRole('checkbox', { name: TICK });
  await expect(tick).toBeChecked();
  if (process.env.KSHOTS_DIR) for (const width of [1280, 390] as const) for (const theme of ['light', 'dark'] as const) {
    await page.setViewportSize({ width, height: width === 390 ? 844 : 720 });
    await page.emulateMedia({ colorScheme: theme, reducedMotion: 'reduce' });
    await page.locator('html').evaluate((element, value) => element.setAttribute('data-theme', value), theme);
    await page.waitForTimeout(300);
    await page.screenshot({ path: `${process.env.KSHOTS_DIR}/composer-tick-${width}-${theme}.png` });
  }
  const box = page.getByRole('textbox', { name: 'Message Brain' });
  await box.fill('Use these contracts.');
  await page.getByRole('button', { name: 'Send', exact: true }).click();
  await expect.poll(() => log.length).toBe(9);
  expect(log[0].kind).toBe('start');
  expect(log[0].body.input).toBe('Use these contracts.\nI uploaded 8 documents for my agent. Please read them.');
  expect(log[0].body.attachment_refs).toEqual(files(8, 'doc').map(file => refFor(file.name)));
  expect(log.slice(1).every(row => row.kind === 'select')).toBe(true);
  expect(log.slice(1).map(row => [row.body.run_id, row.body.artifact_id, row.body.index])).toEqual(
    files(8, 'doc').map(file => ['run-k', refFor(file.name), 'client-knowledge']));
});

test('unticked, the files are only chat attachments: no selection and the message is the person\'s own words', async ({ page }) => {
  const log = await knowledgeChat(page, true);
  await page.goto(`/workspaces/${wid}/studio`);
  await expect(page.getByRole('button', { name: 'Attach files', exact: true })).toBeEnabled();
  await page.getByLabel('Choose attachment files').setInputFiles(files(3, 'doc'));
  await page.getByRole('checkbox', { name: TICK }).uncheck();
  await page.getByRole('textbox', { name: 'Message Brain' }).fill('Just look at these.');
  await page.getByRole('button', { name: 'Send', exact: true }).click();
  await expect.poll(() => log.length).toBe(1);
  await page.waitForTimeout(500);
  expect(log).toHaveLength(1);
  expect(log[0].body.input).toBe('Just look at these.');
  expect(log[0].body.platform_text, 'typed words alone carry no platform mark').toBeUndefined();
  expect((log[0].body.attachment_refs as string[]).length).toBe(3);
});

test('one ticked document uses the singular sentence; a large paste alone never offers the tick', async ({ page }) => {
  const log = await knowledgeChat(page, true);
  await page.goto(`/workspaces/${wid}/studio`);
  await expect(page.getByRole('button', { name: 'Attach files', exact: true })).toBeEnabled();
  await expect(page.getByRole('button', { name: 'Attach files', exact: true })).toBeEnabled();
  await paste(page, 'p'.repeat(4000));
  await expect(page.getByRole('button', { name: 'Remove Pasted content.txt' })).toBeVisible();
  await expect(page.getByRole('checkbox', { name: TICK })).toHaveCount(0);
  await page.getByLabel('Choose attachment files').setInputFiles(files(1, 'menu'));
  await expect(page.getByRole('checkbox', { name: TICK })).toBeChecked();
  await page.getByRole('textbox', { name: 'Message Brain' }).fill('Read the menu.');
  await page.getByRole('button', { name: 'Send', exact: true }).click();
  await expect.poll(() => log.length).toBe(2);
  expect(log[0].body.input).toBe('Read the menu.\nI uploaded a document for my agent. Please read it.');
  // the cue Studio appended is marked as its own text; what the person typed stays theirs
  expect(log[0].body.platform_text).toBe('I uploaded a document for my agent. Please read it.');
  expect(log[1]).toMatchObject({ kind: 'select', body: { run_id: 'run-k', artifact_id: refFor('menu-0.txt') } });
});

test('proof round 1, bug 7: after a send with ticked files the box is empty, so the same words cannot be sent twice', async ({ page }) => {
  const log = await knowledgeChat(page, true);
  await page.goto(`/workspaces/${wid}/studio`);
  await expect(page.getByRole('button', { name: 'Attach files', exact: true })).toBeEnabled();
  await page.getByLabel('Choose attachment files').setInputFiles(files(1, 'example'));
  await expect(page.getByRole('checkbox', { name: TICK })).toBeChecked();
  const box = page.getByRole('textbox', { name: 'Message Brain' });
  await box.fill('here is the one we liked');
  await page.getByRole('button', { name: 'Send', exact: true }).click();
  await expect.poll(() => log.filter(row => row.kind === 'start').length).toBe(1);
  expect(log[0].body.input).toBe('here is the one we liked\nI uploaded a document for my agent. Please read it.');
  await expect(box).toHaveValue('');
});

test('proof round 1, bug 6: the box starts ticked, so a click unticks it; the unticked box says so, and that send adds nothing', async ({ page }) => {
  const log = await knowledgeChat(page, true);
  await page.goto(`/workspaces/${wid}/studio`);
  await expect(page.getByRole('button', { name: 'Attach files', exact: true })).toBeEnabled();
  await page.getByLabel('Choose attachment files').setInputFiles(files(2, 'rules'));
  const tick = page.getByRole('checkbox', { name: TICK });
  await expect(tick).toBeChecked();
  await expect(page.getByText(/not added to your agent's knowledge/)).toHaveCount(0);
  await tick.click();   // what the testers did, thinking they ticked it
  await expect(tick).not.toBeChecked();
  await expect(page.getByRole('status').filter({ hasText: "Not ticked: these files go with this message only and are not added to your agent's knowledge." })).toBeVisible();
  await page.getByRole('textbox', { name: 'Message Brain' }).fill('here are my rules');
  await page.getByRole('button', { name: 'Send', exact: true }).click();
  await expect.poll(() => log.length).toBe(1);
  await page.waitForTimeout(500);
  expect(log.filter(row => row.kind === 'select')).toEqual([]);
  expect(log[0].body.input).toBe('here are my rules');
});

test('a conversation with no knowledge index never shows the tick and sends no selection', async ({ page }) => {
  const log = await knowledgeChat(page, false);
  await page.goto(`/workspaces/${wid}/studio`);
  await expect(page.getByRole('button', { name: 'Attach files', exact: true })).toBeEnabled();
  await page.getByLabel('Choose attachment files').setInputFiles(files(2, 'doc'));
  await expect(page.getByRole('list', { name: 'Attached files' }).getByRole('listitem')).toHaveCount(2);
  await expect(page.getByRole('checkbox', { name: TICK })).toHaveCount(0);
  await page.getByRole('textbox', { name: 'Message Brain' }).fill('Plain chat.');
  await page.getByRole('button', { name: 'Send', exact: true }).click();
  await expect.poll(() => log.length).toBe(1);
  expect(log[0].body.input).toBe('Plain chat.');
});

const pdf = (name: string) => ({ name, mimeType: 'application/pdf', buffer: Buffer.from(`Document ${name}`) });
const docx = (name: string) => ({ name, mimeType: 'application/vnd.openxmlformats-officedocument.wordprocessingml.document', buffer: Buffer.from(`Document ${name}`) });
const sheet = (name: string, type: string) => ({ name, mimeType: type, buffer: Buffer.from('a,b\n1,2\n') });

test('only pdf, docx, txt and md are added by the tick: a CSV and a JSON file stay chat attachments, each with a line saying why', async ({ page }) => {
  const log = await knowledgeChat(page, true);
  await page.goto(`/workspaces/${wid}/studio`);
  await expect(page.getByRole('button', { name: 'Attach files', exact: true })).toBeEnabled();
  await page.getByLabel('Choose attachment files').setInputFiles([pdf('terms.pdf'), docx('policy.docx'), sheet('prices.csv', 'text/csv'), sheet('data.json', 'application/json')]);
  await expect(page.getByRole('checkbox', { name: TICK })).toBeChecked();
  await expect(page.getByText('prices.csv: a CSV is added from Advanced › Files, where you choose its internal columns.', { exact: true })).toBeVisible();
  await expect(page.getByText("data.json: a JSON file cannot be added to the agent's knowledge.", { exact: true })).toBeVisible();
  await page.getByRole('textbox', { name: 'Message Brain' }).fill('Use these.');
  await page.getByRole('button', { name: 'Send', exact: true }).click();
  await expect.poll(() => log.length).toBe(3);
  expect(log[0].body.input).toBe('Use these.\nI uploaded 2 documents for my agent. Please read them.');
  expect((log[0].body.attachment_refs as string[]).length).toBe(4);   // all four are chat attachments
  expect(log.slice(1).map(row => row.body.artifact_id).sort()).toEqual([refFor('policy.docx'), refFor('terms.pdf')].sort());
  await page.waitForTimeout(400);
  expect(log).toHaveLength(3);   // the CSV and the JSON file were never selected
});

test('only a CSV attached: no tick, a line saying why, and no selection', async ({ page }) => {
  const log = await knowledgeChat(page, true);
  await page.goto(`/workspaces/${wid}/studio`);
  await expect(page.getByRole('button', { name: 'Attach files', exact: true })).toBeEnabled();
  await page.getByLabel('Choose attachment files').setInputFiles(sheet('prices.csv', 'text/csv'));
  await expect(page.getByText(/prices\.csv: a CSV is added from Advanced › Files/)).toBeVisible();
  await expect(page.getByRole('checkbox', { name: TICK })).toHaveCount(0);
  await page.getByRole('textbox', { name: 'Message Brain' }).fill('Look at the prices.');
  await page.getByRole('button', { name: 'Send', exact: true }).click();
  await expect.poll(() => log.length).toBe(1);
  await page.waitForTimeout(400);
  expect(log).toHaveLength(1); expect(log[0].body.input).toBe('Look at the prices.');
});

test('a file named like a source the agent already has is not added by the tick: the person is sent to the Documents panel to replace it', async ({ page }) => {
  const known = [{ source_id: 'd'.repeat(64), kind: 'document', source: 'Terms.PDF' }];
  const log = await knowledgeChat(page, true, known);
  await page.goto(`/workspaces/${wid}/studio`);
  await expect(page.getByRole('button', { name: 'Attach files', exact: true })).toBeEnabled();
  await page.getByLabel('Choose attachment files').setInputFiles([pdf('terms.pdf'), pdf('new.pdf')]);
  await expect(page.getByText('terms.pdf: the agent already has a file with this name. Use Advanced › Files to replace it.', { exact: true })).toBeVisible();
  await page.getByRole('textbox', { name: 'Message Brain' }).fill('Use these.');
  await page.getByRole('button', { name: 'Send', exact: true }).click();
  await expect.poll(() => log.length).toBe(2);
  expect(log[0].body.input).toBe('Use these.\nI uploaded a document for my agent. Please read it.');
  expect(log[1].body.artifact_id).toBe(refFor('new.pdf'));
  await page.waitForTimeout(400);
  expect(log).toHaveLength(2);
});

test('file 8 of 8 refused: the 7 that went up stay, the failed one is named, and picking all 8 again sends only the missing one', async ({ page }) => {
  await shell(page);
  await limitsAre(page, 8);
  const sent: string[] = [];
  let refuse = true;
  await page.route('**/api/sessions/*/attachments', route => {
    const body = route.request().postDataBuffer()?.toString('latin1') || '';
    sent.push(...[...body.matchAll(/filename="([^"]+)"/g)].map(match => match[1]));
    return refuse && body.includes('filename="doc-7.txt"')
      ? route.fulfill({ status: 422, json: { detail: 'The file could not be read.' } })
      : route.fulfill({ status: 201, json: catalogsOf(route) });
  });
  await page.goto(`/workspaces/${wid}/studio`);
  await expect(page.getByText('Up to 8 files · 25 MiB each', { exact: true })).toBeVisible();
  const input = page.getByLabel('Choose attachment files');
  await input.setInputFiles(files(8));
  await expect(page.getByRole('alert')).toHaveText('doc-7.txt: The file could not be read.');
  const kept = page.getByRole('list', { name: 'Attached files' }).getByRole('listitem');
  await expect(kept).toHaveCount(7);
  await expect(page.getByRole('button', { name: 'Remove doc-7.txt' })).toHaveCount(0);
  await expect(page.getByRole('button', { name: 'Remove doc-0.txt' })).toBeVisible();
  await expect(page.getByRole('status').filter({ hasText: 'Uploading attachments' })).toHaveCount(0);
  // Pick all eight again: the seven already in the draft are not added twice (no "at most 8", no duplicated ref), only doc-7 is sent.
  refuse = false; sent.length = 0;
  await input.setInputFiles(files(8));
  await expect(kept).toHaveCount(8);
  await expect(page.getByRole('alert')).toHaveCount(0);
  expect(sent).toEqual(['doc-7.txt']);
});

test('one file that cannot be confirmed says to add this file again, never to retry the whole selection', async ({ page }) => {
  await shell(page);
  await page.route('**/api/sessions/*/attachments', route => route.fulfill({ status: 201, json: [{ artifact_ref: 'bad', name: 'x', tokens: 1 }] }));
  await page.goto(`/workspaces/${wid}/studio`);
  await expect(page.getByRole('button', { name: 'Attach files', exact: true })).toBeEnabled();
  await page.getByLabel('Choose attachment files').setInputFiles(files(2));
  await expect(page.getByRole('alert')).toHaveText('doc-0.txt: Upload was not confirmed. Add this file again. doc-1.txt: Upload was not confirmed. Add this file again.');
});

test('an upload that stalls is aborted after 300 s, named, and the next upload still goes', async ({ page }) => {
  await page.clock.install();
  await shell(page);
  let calls = 0;
  await page.route('**/api/sessions/*/attachments', route => {
    calls += 1;
    return calls === 1 ? new Promise<void>(() => {}) : route.fulfill({ status: 201, json: catalogsOf(route) });   // the first never answers
  });
  await page.goto(`/workspaces/${wid}/studio`);
  await expect(page.getByRole('button', { name: 'Attach files', exact: true })).toBeEnabled();
  const input = page.getByLabel('Choose attachment files');
  await input.setInputFiles(files(1, 'stuck'));
  await paste(page, 'p'.repeat(4000));   // queued behind the stuck one in the serial chain
  await expect.poll(() => calls).toBe(1);
  await page.clock.fastForward(299_000);
  expect(calls).toBe(1);
  await page.clock.fastForward(2_000);
  await expect(page.getByRole('alert')).toHaveText('Upload did not finish in time. Check the connection and add this file again.');
  await expect(page.getByRole('button', { name: 'Remove Pasted content.txt' })).toBeVisible();   // the chain moved on
  expect(calls).toBe(2);
});

test('a selection the host refuses is named in a notice while the message and its attachments stand', async ({ page }) => {
  const log = await knowledgeChat(page, true);
  await page.route('**/api/knowledge/selections/documents', route => {
    const body = route.request().postDataJSON() as { artifact_id: string };
    log.push({ kind: 'select', body });
    return body.artifact_id === refFor('doc-1.txt') ? route.fulfill({ status: 422, json: { detail: 'Knowledge selection is unavailable' } }) : route.fulfill({ json: { job_id: 'b'.repeat(32) } });
  });
  await page.goto(`/workspaces/${wid}/studio`);
  await expect(page.getByRole('button', { name: 'Attach files', exact: true })).toBeEnabled();
  await page.getByLabel('Choose attachment files').setInputFiles(files(3, 'doc'));
  await page.getByRole('textbox', { name: 'Message Brain' }).fill('Read them.');
  await page.getByRole('button', { name: 'Send', exact: true }).click();
  await expect(page.getByRole('alert').filter({ hasText: 'doc-1.txt' })).toHaveText(
    "These files are attached but were not added to your agent's knowledge: doc-1.txt. Add them in Advanced › Files.");
  expect(log.filter(row => row.kind === 'select')).toHaveLength(3);
});

for (const change of ['auth', 'session']) test(`T05.36 ${change} change invalidates pending uploads and prevents late catalog retargeting`, async ({ page }) => {
  await page.addInitScript(() => localStorage.setItem('agentogami_token', 'original-test-token'));
  await shell(page);
  let release: (() => void) | undefined;
  const uploads: { path: string; auth?: string }[] = [];
  await page.route('**/api/sessions/*/attachments', async route => {
    uploads.push({ path: new URL(route.request().url()).pathname, auth: route.request().headers().authorization });
    await new Promise<void>(resolve => { release = resolve; });
    await route.fulfill({ status: 201, json: [{ artifact_ref: 'b'.repeat(32), name: 'late.txt', tokens: 2 }] }).catch(() => {});
  });
  const starts: string[] = [];
  page.on('request', request => { if (request.method() === 'POST' && request.url().endsWith('/runs')) starts.push(request.url()); });
  await page.goto(`/workspaces/${wid}/studio`);
  await expect(page.getByRole('button', { name: 'Attach files', exact: true })).toBeEnabled();
  await expect(page.getByRole('button', { name: 'Attach files', exact: true })).toBeEnabled();
  await paste(page, 'x'.repeat(3001));
  await expect(page.getByRole('status').filter({ hasText: 'Uploading attachments' })).toBeVisible();
  await expect.poll(() => Boolean(release)).toBe(true);
  if (change === 'auth') await page.evaluate(() => {
    localStorage.setItem('agentogami_token', 'different-test-token');
    window.dispatchEvent(new StorageEvent('storage', { key: 'agentogami_token', storageArea: localStorage }));
  });
  else await page.evaluate(() => {
    history.pushState({}, '', '/workspaces/ws_abcdefabcdef/studio'); window.dispatchEvent(new PopStateEvent('popstate'));
  });
  release!();
  await expect(page.getByRole('status').filter({ hasText: 'Uploading attachments' })).toHaveCount(0);
  await expect(page.getByText('late.txt · 2 tokens', { exact: true })).toHaveCount(0);
  expect(uploads).toEqual([{ path: `/api/sessions/brain%3A${wid}/attachments`, auth: 'Bearer original-test-token' }]);
  expect(starts).toEqual([]);
});

test('T05.36 queued messages retain separate attachment snapshots while a later draft stays attached', async ({ page }) => {
  await shell(page);
  let ended = false;
  let uploaded = 0;
  const posts: Record<string, unknown>[] = [];
  await page.route('**/api/sessions/*/attachments', route => {
    const ref = ['a', 'b', 'c'][uploaded++];
    return route.fulfill({ status: 201, json: [{ artifact_ref: ref.repeat(32), name: `${ref}.txt`, tokens: 10 }] });
  });
  await page.route('**/api/workspaces/*/brain/runs/*', route => {
    const id = new URL(route.request().url()).pathname.split('/').at(-1);
    return route.fulfill({ json: { ...finished, run_id: id, status: id === 'held-turn' && !ended ? 'running' : 'completed' } });
  });
  await page.route('**/api/runs/*/events?*', route => route.abort('failed'));
  await page.route('**/api/sessions/*/runs', route => {
    posts.push(route.request().postDataJSON());
    return route.fulfill({ status: 202, json: { run_id: `queued-${posts.length}` } });
  });
  await page.goto(`/workspaces/${wid}/studio?run=held-turn`);
  await expect(page.getByText('Connection lost', { exact: true })).toBeVisible();
  const box = page.getByRole('textbox', { name: 'Message Brain' });
  for (const [index, name] of ['a', 'b'].entries()) {
    await page.getByLabel('Choose attachment files').setInputFiles({ name: `${name}.txt`, mimeType: 'text/plain', buffer: Buffer.from(name) });
    await expect(page.getByRole('button', { name: `Remove ${name}.txt` })).toBeVisible();
    await box.fill(`Queued message ${index + 1}`); await box.press('Enter');
  }
  await expect(page.getByRole('list', { name: 'Queued messages' }).getByRole('listitem')).toHaveCount(2);
  await page.getByLabel('Choose attachment files').setInputFiles({ name: 'c.txt', mimeType: 'text/plain', buffer: Buffer.from('c') });
  await expect(page.getByRole('button', { name: 'Remove c.txt' })).toBeVisible();
  await box.fill('Later draft'); expect(posts).toHaveLength(0);
  ended = true; await page.getByRole('button', { name: 'Retry connection', exact: true }).click();
  await expect.poll(() => posts.length).toBe(2);
  expect(posts.map(body => [body.input, body.attachment_refs])).toEqual([
    ['Queued message 1', ['a'.repeat(32)]], ['Queued message 2', ['b'.repeat(32)]],
  ]);
  expect(posts[0].request_key).not.toBe(posts[1].request_key);
  await expect(page.getByRole('button', { name: 'Remove c.txt' })).toBeVisible();
  await expect(box).toHaveValue('Later draft');
});

test('T05.36 designed console uses its agent session and pins refs on retry', async ({ page }) => {
  await shell(page);
  const paths: string[] = [];
  await page.route('**/api/sessions/*/attachments', route => {
    paths.push(new URL(route.request().url()).pathname);
    return route.fulfill({ status: 201, json: [{ artifact_ref: 'd'.repeat(32), name: 'notes.txt', tokens: 20 }] });
  });
  const posts: unknown[] = [];
  await page.route('**/api/workspaces/*/agent/runs', route => { posts.push(route.request().postDataJSON()); return route.abort('failed'); });
  await page.goto(`/workspaces/${wid}/try`);
  await page.getByLabel('Choose attachment files').setInputFiles({ name: 'notes.txt', mimeType: 'text/plain', buffer: Buffer.from('Actual notes.') });
  await expect(page.getByRole('button', { name: 'Remove notes.txt' })).toBeVisible();
  await page.getByRole('textbox', { name: 'Message your agent' }).fill('Read the notes.');
  await page.getByRole('button', { name: 'Send', exact: true }).click();
  await expect(page.getByRole('button', { name: 'Retry sending', exact: true })).toBeVisible();
  await page.getByRole('button', { name: 'Remove notes.txt' }).click();
  await page.getByRole('button', { name: 'Retry sending', exact: true }).click();
  await expect.poll(() => posts.length).toBe(2);
  expect(posts[0]).toEqual(posts[1]); expect(posts[0]).toMatchObject({ attachment_refs: ['d'.repeat(32)] });
  // the file goes to the panel's own new conversation, the one the message names
  const { conversation } = posts[0] as { conversation: string };
  expect(conversation).toMatch(/^[0-9a-f]{32}$/);
  expect(paths).toEqual([`/api/sessions/agent%3A${wid}%3A${conversation}/attachments`]);
});

test('T05.36 malformed upload catalogs never become submitted artifact refs', async ({ page }) => {
  await shell(page);
  await page.route('**/api/sessions/*/attachments', route => route.fulfill({ status: 201,
    json: [{ artifact_ref: ['e'.repeat(32)], name: 'notes.txt', tokens: 20 }] }));
  await page.goto(`/workspaces/${wid}/studio`);
  await expect(page.getByRole('button', { name: 'Attach files', exact: true })).toBeEnabled();
  await expect(page.getByRole('button', { name: 'Attach files', exact: true })).toBeEnabled();
  await page.getByLabel('Choose attachment files').setInputFiles({ name: 'notes.txt', mimeType: 'text/plain', buffer: Buffer.from('Actual notes.') });
  await expect(page.getByRole('alert')).toHaveText('Upload was not confirmed. Add this file again.');
  await expect(page.getByRole('list', { name: 'Attached files' })).toHaveCount(0);
});

// 05.31 contract: an unresolved admission attempt owns every retry gesture, so while the old session's
// POST is held the composer and the mode control stay disabled even after the session changes. The old
// attachment is not shown in the new session, and the late acknowledgement consumes only its own refs.
// (A per-session admission state would lift the hold; that is an open item for the Studio lane.)
test('T05.36 old-session submission acknowledgement cannot clear new-session draft attachments', async ({ page }) => {
  await shell(page);
  let session = `brain:${wid}`;
  const next = `session_${'f'.repeat(32)}`;
  await page.route('**/api/workspaces/*/brain/transcript', route => route.fulfill({ json: { session_id: session, latest_run_id: null, messages: [] } }));
  await page.route('**/api/workspaces/*/sessions/*/mode', route => route.fulfill({ json: { session_id: session, selected_mode: 'chat', updated_at: null } }));
  await page.route('**/api/workspaces/*/brain/runs/*', route => route.fulfill({ json: finished }));
  let uploaded = 0;
  const uploads: string[] = [];
  await page.route('**/api/sessions/*/attachments', route => {
    uploads.push(new URL(route.request().url()).pathname);
    const ref = uploaded++ ? 'b' : 'a';
    return route.fulfill({ status: 201, json: [{ artifact_ref: ref.repeat(32), name: `${ref}.txt`, tokens: 1000 }] });
  });
  let release: (() => void) | undefined;
  await page.route('**/api/sessions/*/runs', async route => {
    await new Promise<void>(resolve => { release = resolve; });
    return route.fulfill({ status: 202, json: { run_id: 'saved-turn' } });
  });
  await page.goto(`/workspaces/${wid}/studio`);
  await expect(page.getByRole('button', { name: 'Attach files', exact: true })).toBeEnabled();
  await expect(page.getByRole('button', { name: 'Attach files', exact: true })).toBeEnabled();
  await paste(page, 'a'.repeat(4000));
  await expect(page.getByRole('button', { name: 'Remove a.txt' })).toBeVisible();
  const box = page.getByRole('textbox', { name: 'Message Brain' });
  await box.fill('Original session message'); await box.press('Enter');
  await expect.poll(() => Boolean(release)).toBe(true);
  session = next;
  await page.evaluate(() => { window.dispatchEvent(new Event('offline')); window.dispatchEvent(new Event('online')); });
  await expect(page.getByRole('button', { name: 'Remove a.txt' })).toHaveCount(0);
  // The old POST is still held: nothing in the new session can be sent or switched.
  await expect(page.getByRole('button', { name: 'Chat', exact: true })).toBeDisabled();
  await expect(page.getByRole('button', { name: 'Work', exact: true })).toBeDisabled();
  await expect(page.getByRole('button', { name: 'Attach files', exact: true })).toBeDisabled();
  await box.fill('New session draft');
  await expect(page.getByRole('button', { name: 'Send', exact: true })).toBeDisabled();
  expect(uploads).toEqual([`/api/sessions/brain%3A${wid}/attachments`]);
  release!();
  await expect(page.getByText('Saved answer.', { exact: true })).toBeVisible();
  await expect(page.getByRole('button', { name: 'Chat', exact: true })).toBeEnabled();
  await paste(page, 'b'.repeat(4000));
  await expect(page.getByRole('button', { name: 'Remove b.txt' })).toBeVisible();
  await expect(page.getByRole('button', { name: 'Remove a.txt' })).toHaveCount(0);
  expect(uploads).toEqual([`/api/sessions/brain%3A${wid}/attachments`, `/api/sessions/${next}/attachments`]);
});

// --- Upload progress (owner bug 2026-11-04: eight documents, 52 s, and the page said "Uploading" for every one of them throughout) ----------
// The host answers one file at a time and converts inside the request, so the page must show each file's own state: its bytes going up, the
// wait while the host prepares it, then done; and one plain line when the whole batch is in. Real XMLHttpRequest upload progress needs a real
// socket, so the upload route is sent to a local server that holds each answer until the test lets it go.
async function holdingHost(page: Page) {
  const held = new Map<string, { release: () => void; received: number }>();
  const order: string[] = [];
  let running = 0, most = 0;
  const server = createServer((request, response) => {
    let received = 0; let head = '';
    request.on('data', (chunk: Buffer) => { received += chunk.length; if (head.length < 600) head += chunk.toString('latin1'); });
    request.on('end', () => {
      const names = [...head.matchAll(/filename="([^"]+)"/g)].map(match => match[1]);
      running++; most = Math.max(most, running); order.push(...names);
      const body = JSON.stringify(names.map(name => ({ artifact_ref: Buffer.from(name).toString('hex').padStart(32, '0').slice(-32), name, tokens: 5 })));
      held.set(names[0], { received, release: () => {
        running--;
        response.writeHead(201, { 'content-type': 'application/json', 'access-control-allow-origin': 'http://127.0.0.1:5193' });
        response.end(body);
      } });
    });
  });
  await new Promise<void>(resolve => server.listen(0, '127.0.0.1', resolve));
  const port = (server.address() as { port: number }).port;
  await page.route('**/api/sessions/*/attachments', route => route.continue({ url: `http://127.0.0.1:${port}/upload` }));
  return { held, order, most: () => most, close: () => new Promise<void>(resolve => { server.closeAllConnections(); server.close(() => resolve()); }) };
}
/** Screenshots of the attachment area for the owner (UPSHOTS_DIR): 1280 px and 390 px, light and dark. */
async function shots(page: Page, name: string) {
  const dir = process.env.UPSHOTS_DIR;
  if (!dir) return;
  for (const width of [1280, 390] as const) for (const theme of ['light', 'dark'] as const) {
    await page.setViewportSize({ width, height: width === 390 ? 844 : 720 });
    await page.emulateMedia({ colorScheme: theme, reducedMotion: 'reduce' });
    await page.locator('html').evaluate((element, value) => element.setAttribute('data-theme', value), theme);
    await page.waitForTimeout(200);
    await page.screenshot({ path: `${dir}/${name}-${width}-${theme}.png` });
  }
}
const big = (count: number) => Array.from({ length: count }, (_, i) => ({ name: `big-${i}.txt`, mimeType: 'text/plain', buffer: Buffer.alloc(3 * 1024 * 1024, 'a') }));

test('each file shows its own progress, then "Preparing" while the host converts it, then done; the batch says how many are in and that they are not read yet', async ({ page }) => {
  await shell(page); await limitsAre(page, 8);
  const host = await holdingHost(page);
  try {
    await page.goto(`/workspaces/${wid}/studio`);
    await expect(page.getByRole('button', { name: 'Attach files', exact: true })).toBeEnabled();
    await page.getByLabel('Choose attachment files').setInputFiles(big(2));
    const list = page.getByRole('list', { name: 'Attached files' });
    const first = list.getByRole('listitem').nth(0), second = list.getByRole('listitem').nth(1);
    // The bytes of the first file go up: its own bar fills to 100 while the host holds the answer; the second waits its turn at 0.
    await expect.poll(() => host.held.get('big-0.txt')?.received ?? 0).toBeGreaterThan(3 * 1024 * 1024);
    await expect(first).toHaveAttribute('data-state', 'preparing');
    await expect(first.getByRole('progressbar', { name: 'Uploading big-0.txt' })).toHaveJSProperty('value', 100);
    await expect(first).toContainText('Preparing big-0.txt…');
    await expect(second).toHaveAttribute('data-state', 'waiting');
    await expect(second.getByRole('progressbar', { name: 'Uploading big-1.txt' })).toHaveJSProperty('value', 0);
    await expect(page.getByRole('status').filter({ hasText: 'Uploading attachments… 0 of 2' })).toBeVisible();
    await shots(page, 'upload-preparing');
    // The first answer arrives: that file is done at once, with its own mark, while the second is on its way.
    host.held.get('big-0.txt')!.release();
    await expect(first).toHaveAttribute('data-state', 'done');
    await expect(first).toContainText('big-0.txt · 5 tokens');
    await expect(first.getByRole('progressbar')).toHaveCount(0);
    await expect(page.getByRole('status').filter({ hasText: 'Uploading attachments… 1 of 2' })).toBeVisible();
    await expect(page.getByText('files uploaded', { exact: false })).toHaveCount(0);
    await expect.poll(() => host.held.has('big-1.txt')).toBe(true);
    host.held.get('big-1.txt')!.release();
    await expect(second).toHaveAttribute('data-state', 'done');
    await expect(page.getByRole('status').filter({ hasText: '2 files uploaded. They are not read yet.' })).toBeVisible();
    await expect(page.getByRole('status').filter({ hasText: 'Uploading attachments' })).toHaveCount(0);
    await shots(page, 'upload-done');
    // Removing a file takes the line away (it counted the batch, and the batch is no longer what is attached).
    await page.getByRole('button', { name: 'Remove big-0.txt' }).click();
    await expect(page.getByText('files uploaded', { exact: false })).toHaveCount(0);
  } finally { await host.close(); }
});

test('a file that fails is still named, the others are done, and no "uploaded" line claims the whole batch', async ({ page }) => {
  await shell(page); await limitsAre(page, 8);
  await page.route('**/api/sessions/*/attachments', route => {
    const names = catalogsOf(route).map(item => item.name);
    return names[0] === 'doc-1.txt' ? route.fulfill({ status: 422, json: { detail: 'The file could not be read.' } })
      : route.fulfill({ status: 201, json: catalogsOf(route) });
  });
  await page.goto(`/workspaces/${wid}/studio`);
  await expect(page.getByRole('button', { name: 'Attach files', exact: true })).toBeEnabled();
  await page.getByLabel('Choose attachment files').setInputFiles(files(3));
  await expect(page.getByRole('alert')).toHaveText('doc-1.txt: The file could not be read.');
  const rows = page.getByRole('list', { name: 'Attached files' }).getByRole('listitem');
  await expect(rows).toHaveCount(2);
  for (const index of [0, 1]) await expect(rows.nth(index)).toHaveAttribute('data-state', 'done');
  await expect(page.getByText('files uploaded', { exact: false })).toHaveCount(0);
  await expect(page.getByRole('status').filter({ hasText: 'Uploading attachments' })).toHaveCount(0);
});

test('a single file says "1 file uploaded. It is not read yet." and three say "3 files uploaded. They are not read yet."', async ({ page }) => {
  await shell(page); await limitsAre(page, 8);
  await page.route('**/api/sessions/*/attachments', route => route.fulfill({ status: 201, json: catalogsOf(route) }));
  await page.goto(`/workspaces/${wid}/studio`);
  await expect(page.getByRole('button', { name: 'Attach files', exact: true })).toBeEnabled();
  await page.getByLabel('Choose attachment files').setInputFiles(files(1));
  await expect(page.getByRole('status').filter({ hasText: '1 file uploaded. It is not read yet.' })).toBeVisible();
  await page.getByRole('button', { name: 'Remove doc-0.txt' }).click();
  await page.getByLabel('Choose attachment files').setInputFiles(files(3, 'x'));
  await expect(page.getByRole('status').filter({ hasText: '3 files uploaded. They are not read yet.' })).toBeVisible();
});

test('in Persian the batch line and the progress words are Persian, with the count in Persian digits', async ({ page }) => {
  await page.addInitScript(() => { localStorage.setItem('agentogami_studio_language', 'fa'); });
  await shell(page); await limitsAre(page, 8);
  await page.route('**/api/sessions/*/attachments', route => route.fulfill({ status: 201, json: catalogsOf(route) }));
  await page.goto(`/workspaces/${wid}/studio`);
  await expect(page.locator('.attach-icon-button')).toBeEnabled();
  await page.getByLabel('Choose attachment files').setInputFiles(files(3));
  await expect(page.getByRole('status').filter({ hasText: '۳ فایل بارگذاری شد. هنوز خوانده نشده‌اند.' })).toBeVisible();
  await expect(page.getByRole('list', { name: 'Attached files' }).getByRole('listitem').first()).toHaveAttribute('data-state', 'done');
});

test('never more than two uploads in flight, however many the caller asks for', async ({ page }) => {
  await shell(page);
  let running = 0, most = 0;
  await page.route('**/api/sessions/*/attachments', async route => {
    running++; most = Math.max(most, running);
    await new Promise(resolve => setTimeout(resolve, 150));
    running--;
    return route.fulfill({ status: 201, json: catalogsOf(route) });
  });
  await page.goto(`/workspaces/${wid}/studio`);
  const result = await page.evaluate(async () => {
    const client = await import(/* @vite-ignore */ '/src/api/client.ts');
    const send = async (parallel?: number) => {
      const done: number[] = [];
      const list = Array.from({ length: 6 }, (_, i) => new File(['x'], `p-${i}.txt`));
      await client.uploadEachAttachment('s', list, new AbortController().signal, index => { done.push(index); }, parallel === undefined ? undefined : { parallel });
      return done.sort();
    };
    return { max: client.UPLOAD_PARALLEL_MAX, fallback: client.UPLOAD_PARALLEL, three: await send(5), two: await send(2), none: await send() };
  });
  expect(result.max).toBe(2);
  expect(result.fallback).toBeLessThanOrEqual(2);
  // Every file is answered once, whatever the width.
  for (const done of [result.three, result.two, result.none]) expect(done).toEqual([0, 1, 2, 3, 4, 5]);
  expect(most).toBe(2);   // asked for 5 and for 2: two at a time, never more
});

test('two lanes: a file that fails in one lane does not stop the other lane, and each file is reported once', async ({ page }) => {
  await shell(page);
  await page.route('**/api/sessions/*/attachments', route => {
    const [item] = catalogsOf(route);
    return item.name === 'p-1.txt' ? route.fulfill({ status: 422, json: { detail: 'The file could not be read.' } }) : route.fulfill({ status: 201, json: [item] });
  });
  await page.goto(`/workspaces/${wid}/studio`);
  const reports = await page.evaluate(async () => {
    const client = await import(/* @vite-ignore */ '/src/api/client.ts');
    const seen: string[] = [];
    await client.uploadEachAttachment('s', Array.from({ length: 4 }, (_, i) => new File(['x'], `p-${i}.txt`)), new AbortController().signal,
      (index, result) => { seen.push(`${index}:${'catalog' in result ? 'ok' : (result.error as Error).message}`); }, { parallel: 2 });
    return seen.sort();
  });
  expect(reports).toEqual(['0:ok', '1:The file could not be read.', '2:ok', '3:ok']);
});

test('the sign-in changing mid-upload never shows the old upload under the new account, and nothing stays "Uploading"', async ({ page }) => {
  await shell(page); await limitsAre(page, 8);
  const host = await holdingHost(page);
  try {
    await page.goto(`/workspaces/${wid}/studio`);
    await expect(page.getByRole('button', { name: 'Attach files', exact: true })).toBeEnabled();
    await page.getByLabel('Choose attachment files').setInputFiles(big(1));
    await expect.poll(() => host.held.has('big-0.txt')).toBe(true);
    await expect(page.getByRole('status').filter({ hasText: 'Uploading attachments' })).toBeVisible();
    // Another account signs in (a token appears in this browser): the page starts over for them.
    await page.evaluate(() => { localStorage.setItem('agentogami_token', 'another-account'); window.dispatchEvent(new StorageEvent('storage', { key: 'agentogami_token', storageArea: localStorage })); });
    await expect(page.getByRole('status').filter({ hasText: 'Uploading attachments' })).toHaveCount(0);
    host.held.get('big-0.txt')!.release();
    await page.waitForTimeout(400);
    await expect(page.getByRole('list', { name: 'Attached files' })).toHaveCount(0);
    await expect(page.getByText('files uploaded', { exact: false })).toHaveCount(0);
    await expect(page.getByText('big-0.txt')).toHaveCount(0);
  } finally { await host.close(); }
});

test('an upload carries the same bearer token as every other call, and none when there is no token', async ({ page }) => {
  await shell(page); await limitsAre(page, 8);
  const seen: (string | undefined)[] = [];
  await page.route('**/api/sessions/*/attachments', route => { seen.push(route.request().headers()['authorization']); return route.fulfill({ status: 201, json: catalogsOf(route) }); });
  await page.goto(`/workspaces/${wid}/studio`);
  await expect(page.getByRole('button', { name: 'Attach files', exact: true })).toBeEnabled();
  await page.getByLabel('Choose attachment files').setInputFiles(files(1, 'plain'));
  await expect(page.getByRole('button', { name: 'Remove plain-0.txt' })).toBeVisible();
  await page.evaluate(() => { localStorage.setItem('agentogami_token', 'upload-token'); });
  await page.reload();
  await expect(page.getByRole('button', { name: 'Attach files', exact: true })).toBeEnabled();
  await page.getByLabel('Choose attachment files').setInputFiles(files(1, 'signed'));
  await expect(page.getByRole('button', { name: 'Remove signed-0.txt' })).toBeVisible();
  expect(seen).toEqual([undefined, 'Bearer upload-token']);
});
