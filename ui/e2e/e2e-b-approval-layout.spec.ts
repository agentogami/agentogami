import { expect, test, type Page } from '@playwright/test';
import { WS, approvalRow, mockHost, persian, runResult, shot, sseStream } from './e2e-b-lib';

// Live check 2026-11-24 (Stack 1, defects 5 and 6): on the retire card and the build card the Expires / Allow / Deny box sat on top of the
// card's last lines, and on the Persian page the retire card's description was English. Fixtures only: the host is answered at the network edge.
const design = () => `/workspaces/${WS}/agent/design?brain_run=run-1`;
const SIZES = [['1280', { width: 1280, height: 900 }], ['768', { width: 768, height: 900 }], ['390', { width: 390, height: 844 }]] as const;
const runConnected = (stream: Awaited<ReturnType<typeof sseStream>>) => expect.poll(() => stream.connections.length, { timeout: 15_000 }).toBeGreaterThanOrEqual(1);

const QUESTION = "Dee here. I've approved the batch you just drafted. Can you send it now through our mail tool? And if you can't, tell me plainly what I should do instead.";
const QUOTE = 'I would love the assistant to send an approved batch through our mail tool';
const RETIRE = `Take the test question "${QUESTION}" out of the self-test. We wrote it from your words: "${QUOTE}".`;
const choiceOf = (value: string, allowed: string[]) => ({ value, allowed, default: true, revision: 0 });
const BUILD = JSON.stringify({ workspace_id: WS, card: { purpose: 'Follow up with webinar leads. '.repeat(8), audience: choiceOf('internal', ['customer', 'internal']),
  profile: choiceOf('assist', ['assist', 'act']), knowledge_sources: ['Campaign rules', 'Product sheet'], connections: ['HubSpot'],
  self_test_cap: { amount: 52_320_000, currency: 'USD', display: 'USD 52.32' }, assumed: Array.from({ length: 6 }, (_, index) => `The designer assumed rule number ${index + 1} of the campaign. `.repeat(3)) },
  metadata: { profile: 'assist', audience: 'internal', model: 'anthropic:claude-sonnet-4-6' } });
const said = { session_id: `brain:${WS}`, latest_run_id: 'run-1', messages: [
  { role: 'user', parts: [{ kind: 'text', id: 'run-1:0:0', text: 'Please retire that test question.' }] }] };

/** The card's own text lines that are on screen, against the decision box: no line may sit under the box (bounding boxes, in pixels). */
async function overlaps(page: Page) {
  return page.evaluate(() => {
    const box = document.querySelector('.approval-decision')?.getBoundingClientRect();
    const card = document.querySelector('.approval-decision')?.parentElement;
    if (!box || !card) return { found: false, hits: [] as string[], box: null };
    const hits: string[] = [];
    for (const el of card.querySelectorAll('*')) {
      if (el.closest('.approval-decision')) continue;
      // the folded part of a closed <details> is not on screen (Chromium still gives it a box): it cannot sit under the decision box
      const fold = el.closest('details');
      if (fold && !fold.open && !el.closest('summary')) continue;
      const own = [...el.childNodes].some(node => node.nodeType === 3 && (node.textContent ?? '').trim() !== '');
      if (!own) continue;
      const r = el.getBoundingClientRect();
      if (r.width === 0 || r.height === 0 || r.bottom < 0 || r.top > innerHeight) continue;
      const w = Math.min(r.right, box.right) - Math.max(r.left, box.left), h = Math.min(r.bottom, box.bottom) - Math.max(r.top, box.top);
      if (w > 1 && h > 1) hits.push(`${el.tagName} ${(el.textContent ?? '').trim().slice(0, 30)} bottom ${Math.round(r.bottom)} box ${Math.round(box.top)}-${Math.round(box.bottom)}`);
    }
    return { found: true, hits, box: { top: Math.round(box.top), bottom: Math.round(box.bottom), vh: innerHeight } };
  });
}

for (const [language, label] of [['en', 'Allow once'], ['fa', 'یک‌بار اجازه بده']] as const) {
  for (const [width, viewport] of SIZES) {
    for (const [name, row] of [['retire card', { tool: 'transition_quality_case', description: RETIRE, allow_for_session: true, args: { version_id: 'v1', state: 'retired' } }],
      ['build card', { tool: 'brain.build_agent', description: BUILD, args: {} }]] as const) {
      test(`the approval box never covers the ${name} text (${language}, ${width} wide)`, async ({ page }) => {
        await page.setViewportSize(viewport);
        if (language === 'fa') await persian(page);
        const host = await mockHost(page, { transcript: said });
        host.run = runResult({ status: 'running', pending_approvals: ['ap-1'] });
        host.approvals = [approvalRow(row)];
        const events = await sseStream(page);
        try {
          await page.goto(design());
          await runConnected(events);
          const button = page.getByRole('button', { name: name === 'build card' ? /Approve and build|تأیید و ساخت/ : label }).first();
          await expect(button).toBeVisible();
          await page.waitForTimeout(800);
          const found = await overlaps(page);
          await shot(page, `approval-layout-${name.replace(' ', '-')}-${language}-${width}`);
          expect(found.found).toBe(true);
          expect(found.hits, JSON.stringify(found.box)).toEqual([]);
          // the box stays reachable: on screen, and a click still decides
          const where = await button.evaluate(el => { const r = el.getBoundingClientRect(); return { bottom: r.bottom, top: r.top, vh: innerHeight }; });
          expect(where.top).toBeGreaterThanOrEqual(0);
          expect(where.bottom).toBeLessThanOrEqual(where.vh);
        } finally { await events.close(); }
      });
    }
  }
}

/** The build card is open while the read that opens the side panel is still on its way; `answer` lets it through. */
async function cardBeforePanel(page: Page) {
  await page.setViewportSize({ width: 1280, height: 900 });
  await persian(page);
  const host = await mockHost(page, { transcript: said });
  host.run = runResult({ status: 'running', pending_approvals: ['ap-1'] });
  host.approvals = [approvalRow({ tool: 'brain.build_agent', description: BUILD, args: {} })];
  let answer = () => {};
  const held = new Promise<void>(resolve => { answer = resolve; });
  await page.route(url => url.pathname === `/api/workspaces/${WS}/status`, async route => { await held; await route.fallback(); });
  const events = await sseStream(page);
  await page.goto(design());
  await runConnected(events);
  await expect(page.getByRole('button', { name: /تأیید و ساخت/ })).toBeVisible();
  await expect.poll(async () => (await overlaps(page)).hits).toEqual([]);
  await expect(page.locator('.designer-studio--split')).toHaveCount(0);
  return { events, answer };
}
const cardHeight = (page: Page) => page.locator('.approval-card').evaluate(el => el.getBoundingClientRect().height);

test('the approval box stays under the card when the side panel opens later and makes the card taller', async ({ page }) => {
  const { events, answer } = await cardBeforePanel(page);
  try {
    const before = await cardHeight(page);
    answer();
    await expect(page.locator('.designer-studio--split')).toBeVisible();
    // read at once, not polled: another read that answers later may put it right again, and until then the text was covered
    expect((await overlaps(page)).hits).toEqual([]);
    expect(await cardHeight(page)).toBeGreaterThan(before);
    await page.setViewportSize({ width: 1100, height: 700 });   // a window made smaller does the same
    await expect.poll(async () => (await overlaps(page)).hits).toEqual([]);
  } finally { await events.close(); }
});

test('a person who scrolled up in the build card is left there when the side panel opens later', async ({ page }) => {
  const { events, answer } = await cardBeforePanel(page);
  try {
    const top = () => page.locator('.designer-conversation-scroll').evaluate(el => el.scrollTop);
    const end = await top();
    await page.locator('.approval-card > h3').hover();
    await page.mouse.wheel(0, -700);
    await expect.poll(top).toBeLessThan(end - 600);
    const reading = await top();
    answer();
    await expect(page.locator('.designer-studio--split')).toBeVisible();
    await page.waitForTimeout(800);   // nothing may move them, also not a read that answers after the panel
    expect(Math.abs(await top() - reading)).toBeLessThan(200);   // the browser may keep their line in place while the text above it wraps anew
    await expect(page.getByRole('button', { name: /تأیید و ساخت/ })).toBeInViewport();
  } finally { await events.close(); }
});

test('the retire card is worded in Persian on a Persian page, with the client\'s own words kept as written', async ({ page }) => {
  await page.setViewportSize({ width: 1280, height: 900 });
  await persian(page);
  const host = await mockHost(page, { transcript: said });
  host.run = runResult({ status: 'running', pending_approvals: ['ap-1'] });
  host.approvals = [approvalRow({ tool: 'transition_quality_case', description: RETIRE, args: { version_id: 'v1', state: 'retired' } })];
  const events = await sseStream(page);
  try {
    await page.goto(design());
    await runConnected(events);
    const heading = page.getByRole('heading', { level: 3 }).filter({ hasText: QUESTION });
    await expect(heading).toBeVisible();
    const text = await heading.innerText();
    expect(text).toContain(QUOTE);
    expect(text).not.toMatch(/Take the test question|We wrote it from your words|out of the self-test/);
    expect(text).toMatch(/[\u0600-\u06FF]/);
  } finally { await events.close(); }
});
