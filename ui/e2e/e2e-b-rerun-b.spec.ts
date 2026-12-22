import { viewAs } from './view-as';
import { expect, test, type Page } from '@playwright/test';
import { WS, approvalRow, mockHost, persian, runResult, shot, sseStream, PHONE } from './e2e-b-lib';

// The lane B re-run findings N3, N4, N5 and the Persian leftovers (docs: product-ux 05.13, 05.14, 05.16, 05.57).
// UI-only fixtures: the host is answered at the network edge; the run stream is real SSE bytes from a loopback server.
const DESKTOP = { width: 1280, height: 900 };
const design = (run = 'run-1') => `/workspaces/${WS}/agent/design?brain_run=${run}`;
const sleep = (ms: number) => new Promise<void>(resolve => setTimeout(resolve, ms));
/** The run stream is connected (the first page of a cold dev server is slow; a loaded machine too). */
const runConnected = (stream: Awaited<ReturnType<typeof sseStream>>) => expect.poll(() => stream.connections.length, { timeout: 15_000 }).toBeGreaterThanOrEqual(1);

// The dev server compiles a page's modules the first time it is asked for; one visit before the tests makes them measure the page.
test.beforeAll(async ({ browser }) => {
  test.setTimeout(120_000);
  const page = await browser.newPage();
  await mockHost(page);
  for (const path of ['/', design()]) { await page.goto(path); await page.waitForLoadState('networkidle'); }
  await page.close();
});

const taskArgs = (goal: string, doneCriteria = ['It ran.']) => ({ objective: goal, constraints: ['Stay small.'], done_criteria: doneCriteria, limits: { spend: 100000, max_runs: 1 },
  execution_scope: { goal, image_digest: 'sha256:' + 'e'.repeat(64), egress_hosts: [], credential_refs: [], package_index: null, expires_at: '2037-12-31T00:00:00Z' } });
const said = { session_id: `brain:${WS}`, latest_run_id: 'run-1', messages: [
  { role: 'assistant', parts: [{ kind: 'text', id: 'run-0:1:0', text: 'Earlier I drafted the purpose with you. '.repeat(12) }] },
  { role: 'user', parts: [{ kind: 'text', id: 'run-1:0:0', text: 'Please run the experiment abc.' }] }] };

// ---- N3: the decision buttons of an approval card are always in reach ----------------------------------------------------------------
/** Where a button is: inside the viewport, inside the conversation's visible area, and the topmost thing at its centre. */
async function reach(page: Page, name: string | RegExp) {
  const button = page.getByRole('button', { name, exact: typeof name === 'string' }).first();
  await expect(button).toBeVisible();
  return button.evaluate(el => {
    const r = el.getBoundingClientRect();
    const top = document.elementFromPoint(r.left + r.width / 2, r.top + r.height / 2);
    const pane = document.querySelector('.designer-conversation')?.getBoundingClientRect();
    const composer = document.querySelector('.designer-conversation form')?.getBoundingClientRect();
    return { top: Math.round(r.top), bottom: Math.round(r.bottom), vh: innerHeight, covered: top !== el && !el.contains(top), coveredBy: (top?.textContent ?? '').slice(0, 24),
      belowComposer: composer ? r.bottom > composer.top : false, inPane: pane ? r.top >= pane.top && r.bottom <= pane.bottom : true };
  });
}

for (const [profile, viewport] of [['desktop 1280x900', DESKTOP], ['phone 390x844', PHONE], ['small phone 360x640', { width: 360, height: 640 }]] as const) {
  for (const [language, tall] of [['en', false], ['fa', false], ['en', true], ['fa', true]] as const) {
    test(`N3 ${tall ? 'a card taller than the conversation keeps' : 'the approval card opens with'} Allow once / Deny in reach, never under the composer or the nav (${profile}, ${language})`, async ({ page }) => {
      await page.setViewportSize(viewport);
      if (language === 'fa') await persian(page);
      const host = await mockHost(page, { transcript: said });
      host.run = runResult({ status: 'running', pending_approvals: ['ap-1'] });
      host.approvals = [approvalRow({ args: tall ? taskArgs('run the experiment abc and explain what each step did. '.repeat(34), Array.from({ length: 12 }, (_, index) => `Check number ${index + 1} is done and written down. `.repeat(7))) : taskArgs('run the experiment abc'), allow_for_session: true })];
      const events = await sseStream(page);
      try {
        await page.goto(design());
        await runConnected(events);
        const allow = language === 'en' ? 'Allow once' : 'یک‌بار اجازه بده';
        const deny = language === 'en' ? 'Deny' : 'رد کردن';
        await expect(page.getByRole('button', { name: allow, exact: true })).toBeVisible();
        await page.waitForTimeout(800);
        await shot(page, `n3-approval-${tall ? 'tall-' : ''}${viewport.width}x${viewport.height}-${language}`);
        for (const label of [allow, deny]) {
          const where = await reach(page, label);
          expect(where.covered, `${label}: ${JSON.stringify(where)}`).toBe(false);
          expect(where.belowComposer, `${label}: ${JSON.stringify(where)}`).toBe(false);
          expect(where.bottom, `${label}: ${JSON.stringify(where)}`).toBeLessThanOrEqual(where.vh);
        }
        if (tall) {
          // the person reads the long card (up from its end, then back down): the decision buttons stay in reach (they stick to the bottom
          // edge). The card opens scrolled to its end, so reading starts upwards; a scroll past the end moves the row away like any content.
          for (const wheel of [-500, -500, 250, 250]) {
            await page.mouse.move(viewport.width / 2, 400);
            await page.mouse.wheel(0, wheel);
            await page.waitForTimeout(250);
            for (const label of [allow, deny]) {
              const where = await reach(page, label);
              expect(where.covered, `after scrolling by ${wheel}, ${label}: ${JSON.stringify(where)}`).toBe(false);
              expect(where.belowComposer, `after scrolling by ${wheel}, ${label}: ${JSON.stringify(where)}`).toBe(false);
            }
          }
          await shot(page, `n3-scrolled-up-${viewport.width}x${viewport.height}-${language}`);
        }
        // a click still decides (the row is not decoration)
        await page.getByRole('button', { name: allow, exact: true }).click();
        expect(host.posts[0]).toEqual({ path: '/api/approvals/ap-1', body: { decision: 'approve', revision: 1 } });
      } finally { await events.close(); }
    });
  }
}


// ---- N4: the text of a turn is shown once after a reconnect ------------------------------------------------------------------------------
const lead = 'Starting the long job.', finish = 'The long job is finished.';
const saved = (...texts: string[]) => ({ session_id: `brain:${WS}`, latest_run_id: 'run-1', messages: [
  { role: 'user', parts: [{ kind: 'text', id: 'run-1:0:0', text: 'Run the long job' }] },
  ...texts.map((text, index) => ({ role: 'assistant', parts: [{ kind: 'text', id: `run-1:${index * 2 + 1}:0`, text }] }))] });
const occurrences = (text: string, word: string) => text.split(word).length - 1;
const conversation = (page: Page) => page.locator('.designer-conversation').innerText();

test('N4 after the browser goes offline and comes back (three times) a saved message is not shown again in the live card', async ({ page }) => {
  const host = await mockHost(page, { transcript: saved() });
  host.run = runResult({ status: 'running' });
  const events = await sseStream(page);
  try {
    await page.goto(design());
    await runConnected(events);
    events.emit('delta', { kind: 'text', index: 0, text: lead });
    events.emit('tool.started', { tool_call_id: 't1', tool: 'run_code', preview: 'import time' });
    events.emit('tool.completed', { tool_call_id: 't1', tool: 'run_code', error: false, duration: 8, preview: 'done' });
    events.emit('delta', { kind: 'text', index: 0, text: finish });
    await expect(page.locator('.designer-conversation')).toContainText(finish);
    // journey stop 14 (c): the model's answer before a tool and its answer after are two paragraphs live too, never run together
    expect(await conversation(page)).not.toContain(lead + finish);
    for (let round = 1; round <= 3; round++) {
      host.transcript = saved(lead);                  // the host has saved the first message of the turn
      await page.evaluate(() => window.dispatchEvent(new Event('offline')));
      await sleep(600);
      await page.evaluate(() => window.dispatchEvent(new Event('online')));
      await expect(page.getByLabel('Designer message').filter({ hasText: lead })).toBeVisible();
      await page.waitForTimeout(400);
      if (round === 1) await shot(page, 'n4-after-reconnect');
      const text = await conversation(page);
      expect(occurrences(text, lead), `round ${round}: the lead text appears once`).toBe(1);
      expect(occurrences(text, finish), `round ${round}: the later text appears once`).toBe(1);
      expect(text, 'no run-together of the two').not.toContain(lead + finish);
    }
    // the turn ends: the saved conversation holds both messages, the final text is shown once
    host.run = runResult({ status: 'completed', output: finish });
    host.transcript = saved(lead, finish);
    events.emit('run.completed', {}, 1);
    await expect(page.getByLabel('Designer message').filter({ hasText: finish })).toBeVisible();
    await page.waitForTimeout(500);
    const end = await conversation(page);
    expect(occurrences(end, lead)).toBe(1);
    expect(occurrences(end, finish)).toBe(1);
  } finally { await events.close(); }
});

test('N4 a turn that ends with the whole text as its answer shows it once beside the saved messages', async ({ page }) => {
  const host = await mockHost(page, { transcript: saved(lead, finish) });
  host.run = runResult({ status: 'completed', output: lead + finish });
  await page.goto(design());
  await expect(page.getByLabel('Designer message').filter({ hasText: finish })).toBeVisible();
  await page.waitForTimeout(500);
  const text = await conversation(page);
  expect(occurrences(text, lead)).toBe(1);
  expect(occurrences(text, finish)).toBe(1);
});

// ---- N5: the Design page does not open "unavailable" for one cut-off read ------------------------------------------------------------
/** The browser cuts off, before they leave the page, every read of `needle` made in the first `windowMs` after the first one (an abort:
 * the host never sees them), or all of them until the test sets `window.__stop` (window 1e9). The dev server's StrictMode asks twice at
 * once and a built page once; a window after the first read cuts the same either way, and the one automatic retry (a second later)
 * falls outside it. */
async function cutOff(page: Page, needle: string, windowMs: number) {
  await page.addInitScript(([text, window_]) => {
    const w = window as unknown as { __stop?: boolean; __first?: number; fetch: typeof fetch };
    const real = w.fetch.bind(window);
    w.fetch = (input, init) => {
      const url = typeof input === 'string' ? input : input instanceof Request ? input.url : String(input);
      if (url.includes(text as string) && !w.__stop) {
        w.__first ??= performance.now();
        if (performance.now() - w.__first < (window_ as number)) return Promise.reject(new DOMException('The user aborted a request.', 'AbortError'));
      }
      return real(input, init);
    };
  }, [needle, windowMs] as const);
}

test('N5 one cut-off read of the conversation is asked again by itself: the Design page opens with its conversation and Send works', async ({ page }) => {
  await cutOff(page, '/brain/transcript', 400);
  await mockHost(page, { transcript: saved(lead) });
  await page.goto(design(''));
  await expect(page.getByLabel('Designer message').filter({ hasText: lead })).toBeVisible({ timeout: 10_000 });
  await expect(page.getByText('Design conversation unavailable')).toHaveCount(0);
  await page.getByRole('textbox', { name: 'Message your designer' }).fill('Hello');
  await expect(page.getByRole('button', { name: 'Send', exact: true })).toBeEnabled();
  await shot(page, 'n5-opened');
});

test('N5 one cut-off read of the blueprint is asked again by itself', async ({ page }) => {
  await viewAs(page, 'advanced');   // the right-hand panel and the blueprint are Advanced's since slice 3
  await cutOff(page, '/blueprint', 400);
  await mockHost(page);
  await page.goto(design(''));
  await expect(page.locator('.blueprint-tiles')).toBeVisible({ timeout: 10_000 });
  await expect(page.getByText('Blueprint unavailable')).toHaveCount(0);
});

test('N5 when every read is cut off the page says so, and a visible Retry brings the conversation (Send is never off without a way back)', async ({ page }) => {
  await cutOff(page, '/brain/transcript', 1e9);
  await mockHost(page, { transcript: saved(lead) });
  await page.goto(design(''));
  await expect(page.getByText('Design conversation unavailable')).toBeVisible({ timeout: 10_000 });
  await shot(page, 'n5-unavailable-with-retry');
  const retry = page.getByRole('button', { name: 'Retry loading conversation' });
  await expect(retry).toBeVisible();
  await expect(page.getByRole('button', { name: 'Send', exact: true })).toBeDisabled();
  await page.evaluate(() => { (window as unknown as { __stop: boolean }).__stop = true; });      // the network is back
  await retry.click();
  await expect(page.getByLabel('Designer message').filter({ hasText: lead })).toBeVisible();
  await page.getByRole('textbox', { name: 'Message your designer' }).fill('Hello');
  await expect(page.getByRole('button', { name: 'Send', exact: true })).toBeEnabled();
});

test('N5 an answer from the host (a 500) is not asked again behind the person\'s back: it is said at once, with Retry', async ({ page }) => {
  const times: number[] = [];
  await mockHost(page, { transcript: saved(lead) });
  await page.route(url => url.pathname.endsWith('/brain/transcript'), route => { times.push(Date.now()); return route.fulfill({ status: 500, json: { error: 'boom' } }); });
  await page.goto(design(''));
  await expect(page.getByText('Design conversation unavailable')).toBeVisible();
  await page.waitForTimeout(2500);
  // the dev server's StrictMode asks twice at once; an automatic second ask would come a second later
  expect(Math.max(...times) - Math.min(...times), `reads at ${JSON.stringify(times.map(time => time - times[0]))} ms`).toBeLessThan(800);
  await expect(page.getByRole('button', { name: 'Retry loading conversation' })).toBeVisible();
});

// ---- Persian: one kind of digit; the host's fixed error sentences --------------------------------------------------------------------
test('Persian the approval countdown uses Persian digits like every other number; English is unchanged', async ({ page, browser }) => {
  for (const language of ['fa', 'en'] as const) {
    const context = language === 'fa' ? page : await (await browser.newContext({ viewport: DESKTOP })).newPage();
    if (language === 'fa') await persian(context);
    const host = await mockHost(context);
    host.run = runResult({ status: 'running', pending_approvals: ['ap-1'] });
    host.approvals = [approvalRow({ args: taskArgs('run the experiment abc'), expires_at: new Date(Date.now() + 754_000).toISOString() })];
    const events = await sseStream(context);
    try {
      await context.goto(design());
      const timer = context.locator('[role="timer"]').first();
      await expect(timer).toBeVisible();
      const first = await timer.innerText();
      await context.waitForTimeout(1500);
      await shot(context, `persian-timer-${language}`);
      const second = await timer.innerText();
      if (language === 'fa') {
        expect(first, first).toMatch(/^[۰-۹]+:[۰-۹]{2} تا انقضا$/);
        expect(second, second).toMatch(/^[۰-۹]+:[۰-۹]{2} تا انقضا$/);
        expect(second, 'it ticks').not.toBe(first);
        expect(first + second).not.toMatch(/[0-9]/);
      } else {
        expect(first, first).toMatch(/^Expires in 1[12]:[0-9]{2}$/);
        expect(second).not.toBe(first);
      }
    } finally { await events.close(); }
  }
});

test('Persian the host\'s fixed error sentences are in Persian, an unknown one is shown as written, English is untouched', async ({ page }) => {
  await page.route('**/api/**', route => route.fulfill({ status: 404, json: { detail: 'none' } }));
  await page.goto('/');
  const out = await page.evaluate(`(async () => {
    const phrases = await import('/src/components/hostPhrases.ts');
    const i18n = await import('/src/i18n/index.tsx');
    await i18n.loadLanguage('fa');   // other languages are fetched on demand
    const fa = (key, vars) => i18n.translate('fa', key, vars);
    const en = (key, vars) => i18n.translate('en', key, vars);
    const texts = ['Failed to fetch', 'Each file must contain at most 25 MiB.', 'Choose one to 8 files.', 'Upload refused.', 'run start refused',
      'request body too large', 'HTTP 502', 'HTTP 500: the reply was not JSON', 'The saved turn could not be loaded.', 'Attach at most 4 files per message.', 'Something the host never said before'];
    return { fa: texts.map(text => phrases.hostPhrase(text, fa)), en: texts.map(text => phrases.hostPhrase(text, en)), texts };
  })()`) as { fa: string[]; en: string[]; texts: string[] };
  out.fa.slice(0, -1).forEach((mapped, index) => expect(mapped, out.texts[index]).not.toBe(out.texts[index]));
  expect(out.fa.at(-1)).toBe('Something the host never said before');
  expect(out.fa[6]).toBe('پاسخ ناموفق از سرور (HTTP ۵۰۲)');
  expect(out.en).toEqual(out.texts);
});

test('Persian a failed mode read is told in Persian on the page (the browser\'s own "Failed to fetch" included)', async ({ page }) => {
  await persian(page);
  await mockHost(page);
  await page.route(url => url.pathname.endsWith('/mode'), route => route.abort());
  await page.goto(design(''));
  await expect(page.getByText('اتصال به سرور برقرار نشد.').first()).toBeVisible({ timeout: 10_000 });
  await shot(page, 'persian-mode-error');
  await expect(page.getByText('Failed to fetch')).toHaveCount(0);
});

test('Persian a refused upload is told in Persian on the page', async ({ page }) => {
  await persian(page);
  await mockHost(page);
  await page.route(url => /\/attachments$/.test(url.pathname), route => route.fulfill({ status: 413, json: { error: 'Each file must contain at most 25 MiB.' } }));
  await page.goto(design(''));
  await expect(page.getByRole('textbox', { name: 'پیام به طراح' }).or(page.locator('textarea').first())).toBeEnabled({ timeout: 10_000 });
  await page.locator('input[type="file"]').first().setInputFiles({ name: 'big.txt', mimeType: 'text/plain', buffer: Buffer.from('x') });
  await expect(page.getByText('هر فایل حداکثر می‌تواند ۲۵ مگابایت (MiB) باشد.')).toBeVisible();
  await shot(page, 'persian-upload-error');
  await expect(page.getByText('Each file must contain')).toHaveCount(0);
});

test('Persian the Inbox countdown of a waiting approval uses Persian digits too', async ({ page }) => {
  await persian(page);
  await mockHost(page);
  await page.route(url => url.pathname === '/api/inbox', route => route.fulfill({ json: { count: 1, questions: [], weekly_alerts: [], comments_to_review: [],
    approvals: [{ agent_name: 'Blue Door FAQ', workspace_id: WS, approval: approvalRow({ args: taskArgs('run the experiment abc'), expires_at: new Date(Date.now() + 754_000).toISOString() }) }] } }));
  await page.goto('/inbox');
  const line = page.getByText(/تا انقضا/).first();
  await expect(line).toBeVisible();
  await shot(page, 'persian-inbox-timer');
  const text = await line.innerText();
  expect(text, text).toMatch(/^[۰-۹]+:[۰-۹]{2} تا انقضا$/);
});

// Production free-plan pass (journey stop 18): while the build approval waited, the designer's closing sentence showed twice in the live
// card: once as the streamed text and once as the waiting run's saved partial output (the same words). The live stream is the preview of
// that partial; the partial is shown only when nothing streamed (a reload while it waits) or once the run has ended.
test('stop 18 a run waiting for its approval shows its streamed sentence once, not again as its saved partial', async ({ page }) => {
  const closing = "I'll use your clinic's supplied facts to prepare the patient helper.";
  const host = await mockHost(page, { transcript: saved() });
  host.run = runResult({ status: 'running' });
  const events = await sseStream(page);
  try {
    await page.goto(design());
    await runConnected(events);
    events.emit('delta', { kind: 'text', index: 0, text: closing });
    await expect(page.locator('.designer-conversation')).toContainText(closing);
    host.run = runResult({ status: 'waiting_approval', output: closing, partial: closing, pending_approvals: ['ap-1'] });
    host.approvals = [approvalRow({ tool: 'brain.build_agent', description: '{}', args: {} })];
    events.emit('approval.requested', { approval_id: 'ap-1' }, 1);
    await expect(page.getByRole('button', { name: /Approve and build|Allow once/ }).first()).toBeVisible();
    await page.waitForTimeout(500);
    expect(occurrences(await conversation(page), closing), 'the closing sentence appears once').toBe(1);
    // a reload while it waits: nothing streams again, so the saved partial is what shows, once
    await page.reload();
    await expect(page.locator('.designer-conversation')).toContainText(closing);
    await page.waitForTimeout(500);
    expect(occurrences(await conversation(page), closing), 'once after a reload').toBe(1);
  } finally { await events.close(); }
});
