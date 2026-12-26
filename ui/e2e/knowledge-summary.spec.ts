import { mkdirSync } from 'node:fs';
import { join } from 'node:path';
import { expect, test } from '@playwright/test';
import type { Page } from '@playwright/test';
import { viewStorageKey } from '../src/store/viewKey';

// Issue #80,  (cards `rag-spec-summary-model`, `rag-spec-pay`): the documents card says what an AI summary costs BEFORE a file is chosen, and
// "What your agent has read" shows each document's summary, labelled as written by AI, as plain text. The host is mocked at the network edge
// (the cards' own fixture page). Screenshots go to AGENTOGAMI_SHOTS (outside the repo): English left to right and Persian right to left, light
// and dark, desktop and phone width.
const shots = process.env.AGENTOGAMI_SHOTS ?? join(process.cwd(), '..', 'build', 'knowledge-summary-shots');
mkdirSync(shots, { recursive: true });
const viewAs = (page: Page) => page.addInitScript(([key, value]) => { if (!localStorage.getItem(key)) localStorage.setItem(key, value); }, [viewStorageKey(''), 'simple']);
const noSidewaysScroll = (page: Page) => page.evaluate(() => document.documentElement.scrollWidth <= innerWidth);
const SIZES = { desktop: { width: 1280, height: 900 }, phone: { width: 390, height: 844 } } as const;

const source = (id: string, name: string, summary?: Record<string, unknown> | null) => ({ source_id: id.repeat(64).slice(0, 64), kind: 'document', source: name, index: 'client-knowledge', ...(summary === undefined ? {} : { summary }) });
const copy = {
  en: {
    q: '', offer: 'Each document you add also gets a short summary written by AI, so your agent knows what it covers. It uses about 117 credits per document, from your balance.',
    show: 'Read the summary', badge: 'Written by AI', failed: 'No AI summary could be made for this document. Its outline is all there is.',
    unfinished: 'An AI summary was started for this document and did not finish.', writing: 'An AI summary is being written for this document. It will appear here when it is ready.', none: 'Each document you add is read and outlined. No AI summary is written for it on your current plan.',
    text: 'A report on the district’s housing policy: its aims, the funding plan and the results for 2025. <img src=x onerror="window.__pwned=1"> **not bold**',
    names: ['housing-report.pdf', 'price-list.xlsx', 'old-notes.docx', 'plain.md', 'new-upload.pdf'], locale: 'en-US',
  },
  fa: {
    q: '&lang=fa', offer: 'برای هر سندی که اضافه می‌کنید، یک خلاصهٔ کوتاه هم با هوش مصنوعی نوشته می‌شود تا دستیار شما بداند آن سند دربارهٔ چیست. هزینهٔ آن حدود ۱۱۷ اعتبار برای هر سند است و از موجودی شما کم می‌شود.',
    show: 'خواندن خلاصه', badge: 'نوشته‌شده با هوش مصنوعی', failed: 'ساختن خلاصهٔ هوش مصنوعی برای این سند ممکن نشد. فقط فهرست آن در دسترس است.',
    unfinished: 'نوشتن خلاصهٔ هوش مصنوعی برای این سند شروع شد و تمام نشد.', writing: 'خلاصهٔ هوش مصنوعی برای این سند در حال نوشته شدن است. وقتی آماده شد در همین‌جا نمایش داده می‌شود.', none: 'هر سندی که اضافه می‌کنید خوانده و فهرست‌بندی می‌شود. در طرح فعلی شما خلاصهٔ هوش مصنوعی برای آن نوشته نمی‌شود.',
    text: 'گزارشی دربارهٔ سیاست مسکن منطقه: هدف‌ها، برنامهٔ تأمین مالی و نتایج سال ۱۴۰۴. <img src=x onerror="window.__pwned=1"> **پررنگ نیست**',
    names: ['گزارش-مسکن.pdf', 'فهرست-قیمت.xlsx', 'یادداشت-قدیمی.docx', 'ساده.md', 'بارگذاری-تازه.pdf'], locale: 'fa-IR',
  },
} as const;

async function host(page: Page, sources: unknown[], offer?: Record<string, unknown>) {
  await page.route('**/api/workspaces/ws1/events**', route => route.abort());
  await page.route('**/api/workspaces/ws1/designer/knowledge', route => route.fulfill({ json: { workspace_id: 'ws1', index: 'client-knowledge', available: true,
    jobs: [], sources, ...(offer === undefined ? {} : { summary_offer: offer }) } }));
}

for (const lang of ['en', 'fa'] as const) {
  const words = copy[lang];
  const direction = lang === 'en' ? 'ltr' : 'rtl';
  test.describe(`knowledge summaries, ${lang}`, () => {
    test.use({ locale: words.locale });
    for (const [sizeName, size] of Object.entries(SIZES)) {
      for (const theme of ['light', 'dark'] as const) {
        test(`the estimate first, then the summary labelled as written by AI (${lang}, ${theme}, ${sizeName})`, async ({ page }) => {
          await page.addInitScript(value => localStorage.setItem('agentogami_theme', value), theme);
          await page.emulateMedia({ colorScheme: theme });
          await page.setViewportSize(size);
          await viewAs(page);
          const [withSummary, failed, unfinished, plain, writing] = words.names;
          await host(page, [
            source('5', writing, { state: 'writing' }), source('1', withSummary, { state: 'done', text: words.text }), source('2', failed, { state: 'failed' }),
            source('3', unfinished, { state: 'unfinished' }), source('4', plain, null)], { available: true, credits: 117, charged: true });
          await page.goto(`/e2e/designer-cards.html?card=knowledge${words.q}`);
          await page.evaluate(value => { document.documentElement.dataset.theme = value; }, theme);   // this fixture page has no theme-init script
          // a language other than English is fetched before the first render, and the page takes its direction with it
          await expect(page.locator('html')).toHaveCSS('direction', direction);
          // the cost is said before any file is chosen
          await expect(page.getByText(words.offer, { exact: true })).toBeVisible();
          // the summary is behind its own control, labelled, and shown as plain text: markup in it is text, not a tag
          const line = page.locator('li.knowledge-source', { hasText: withSummary });
          await expect(line.getByText(words.badge, { exact: true })).toBeVisible();
          await expect(line.locator('.knowledge-source-summary-text')).toBeHidden();
          await expect(line.locator('summary')).toContainText(words.show);
          await line.locator('summary').click();
          const text = line.locator('.knowledge-source-summary-text');
          await expect(text).toBeVisible();
          await expect(text).toHaveText(words.text);
          await expect(text.locator('img, b, strong')).toHaveCount(0);
          expect(await page.evaluate(() => (window as unknown as { __pwned?: number }).__pwned)).toBeUndefined();
          await expect(page.getByText(words.failed, { exact: true })).toBeVisible();
          await expect(page.getByText(words.unfinished, { exact: true })).toBeVisible();
          await expect(page.locator('li.knowledge-source', { hasText: writing }).getByRole('status')).toHaveText(words.writing);
          await expect(page.locator('li.knowledge-source', { hasText: plain }).locator('details, .knowledge-source-summary-note')).toHaveCount(0);
          expect(await noSidewaysScroll(page), 'sideways scroll').toBe(true);
          if (lang === 'fa') {
            const card = await page.getByRole('region', { name: 'What your agent has read' }).or(page.locator('section.knowledge-card').nth(1)).boundingBox();
            const body = await text.boundingBox();
            expect(body!.x + body!.width, 'the summary ends at the card edge, as right-to-left text does').toBeGreaterThan(card!.x + card!.width / 2);
          }
          await page.screenshot({ path: join(shots, `summary-${lang}-${direction}-${theme}-${sizeName}.png`), fullPage: true });
        });
      }
    }
  });
}

test('a plan with no AI summary is told so before the upload; an older host that sends no offer shows no line', async ({ page }) => {
  await viewAs(page);
  await host(page, [source('1', 'a.pdf')], { available: false, credits: null, charged: false });
  await page.goto('/e2e/designer-cards.html?card=knowledge');
  await expect(page.getByText(copy.en.none, { exact: true })).toBeVisible();
  await page.unrouteAll({ behavior: 'ignoreErrors' });
  await host(page, [source('1', 'a.pdf')]);
  await page.goto('/e2e/designer-cards.html?card=knowledge');
  await expect(page.getByLabel('Add a document')).toBeVisible();
  await expect(page.locator('.knowledge-card-offer')).toHaveCount(0);
});

test('an account that is not charged is told about the summary with no price', async ({ page }) => {
  await viewAs(page);
  await host(page, [], { available: true, credits: null, charged: false });
  await page.goto('/e2e/designer-cards.html?card=knowledge');
  await expect(page.getByText('Each document you add also gets a short summary written by AI, so your agent knows what it covers.', { exact: true })).toBeVisible();
  await expect(page.getByText(/credits/)).toHaveCount(0);
});

test('a charged account whose price is unknown is told it uses credits, and a deployment with summaries off shows no sentence and no price', async ({ page }) => {
  await viewAs(page);
  await host(page, [], { available: true, credits: null, charged: true });
  await page.goto('/e2e/designer-cards.html?card=knowledge');
  await expect(page.getByText('Each document you add also gets a short summary written by AI, so your agent knows what it covers. It uses credits from your balance.', { exact: true })).toBeVisible();
  await page.unrouteAll({ behavior: 'ignoreErrors' });
  await page.route('**/api/workspaces/ws1/events**', route => route.abort());
  await page.route('**/api/workspaces/ws1/designer/knowledge', route => route.fulfill({ json: { workspace_id: 'ws1', index: 'client-knowledge', available: true,
    jobs: [], sources: [], summary_offer: null } }));
  await page.goto('/e2e/designer-cards.html?card=knowledge');
  await expect(page.getByLabel('Add a document')).toBeVisible();
  await expect(page.locator('.knowledge-card-offer')).toHaveCount(0);
  await expect(page.getByText(/AI|credits/)).toHaveCount(0);
});

const writingHost = async (page: Page, answers: (n: number) => Record<string, unknown> | null) => {
  const state = { reads: 0 };
  await page.route('**/api/workspaces/ws1/events**', route => route.abort());
  await page.route('**/api/workspaces/ws1/designer/knowledge', route => {
    state.reads += 1;
    const summary = answers(state.reads);
    return route.fulfill({ json: { workspace_id: 'ws1', index: 'client-knowledge', available: true,
      jobs: [{ job_id: 'a'.repeat(32), index_name: 'client-knowledge', run_id: 'run-2', state: 'complete', pages_read: 1, pages_skipped: [], chunks: 5, cost: { amount: 2, currency: 'USD', usage_complete: true } }],
      sources: [source('1', 'new-upload.pdf', summary)] } });
  });
  return state;
};
const WRITING = 'An AI summary is being written for this document. It will appear here when it is ready.';

test('review N3: the job is complete but the summary is still being written: the list keeps looking and then shows it, with no reload', async ({ page }) => {
  await page.clock.install();
  await viewAs(page);
  const state = await writingHost(page, n => n < 4 ? { state: 'writing' } : { state: 'done', text: 'A finished summary of the upload.' });
  await page.goto('/e2e/designer-cards.html?card=knowledge');
  await expect(page.getByText(WRITING, { exact: true })).toBeVisible();
  expect(await page.getByText(/did not finish/).count()).toBe(0);
  for (let step = 0; step < 12 && state.reads < 4; step += 1) { await page.clock.runFor(2000); await page.waitForTimeout(40); }
  await expect(page.locator('li.knowledge-source summary')).toContainText('Read the summary');
  await page.locator('li.knowledge-source summary').click();
  await expect(page.locator('.knowledge-source-summary-text')).toHaveText('A finished summary of the upload.');
  const settled = state.reads;
  for (let step = 0; step < 10; step += 1) { await page.clock.runFor(2000); await page.waitForTimeout(20); }
  expect(state.reads, 'it stops looking once nothing is being written').toBe(settled);
});

test('review N3: the looking is bounded: a summary that stays "writing" is asked for about 60 times and no more', async ({ page }) => {
  await page.clock.install();
  await viewAs(page);
  const state = await writingHost(page, () => ({ state: 'writing' }));
  await page.goto('/e2e/designer-cards.html?card=knowledge');
  await expect(page.getByText(WRITING, { exact: true })).toBeVisible();
  // two virtual seconds at a time, until the page has asked nothing for a while (or a generous cap, which an unbounded poll would hit)
  for (let step = 0, idle = 0, seen = 0; step < 300 && idle < 10; step += 1) {
    await page.clock.runFor(2000); await page.waitForTimeout(40);
    if (state.reads === seen) idle += 1; else { idle = 0; seen = state.reads; }
  }
  expect(state.reads).toBeGreaterThanOrEqual(55);
  expect(state.reads).toBeLessThanOrEqual(65);
  await expect(page.getByText(WRITING, { exact: true })).toBeVisible();
});

test('review N3: a batch is looked at until its LAST summary: the count starts again when the set being written changes', async ({ page }) => {
  await page.clock.install();
  await viewAs(page);
  const state = { reads: 0 };
  await page.route('**/api/workspaces/ws1/events**', route => route.abort());
  await page.route('**/api/workspaces/ws1/designer/knowledge', route => {
    state.reads += 1;
    // document one is written after 20 reads, document two after 70: more than 60 in all, but 50 after the set changed
    const one = state.reads < 20 ? { state: 'writing' } : { state: 'done', text: 'Summary of the first upload.' };
    const two = state.reads < 70 ? { state: 'writing' } : { state: 'done', text: 'Summary of the second upload.' };
    return route.fulfill({ json: { workspace_id: 'ws1', index: 'client-knowledge', available: true,
      jobs: [{ job_id: 'a'.repeat(32), index_name: 'client-knowledge', run_id: 'run-2', state: 'complete', pages_read: 2, pages_skipped: [], chunks: 9, cost: { amount: 2, currency: 'USD', usage_complete: true } }],
      sources: [source('1', 'first.pdf', one), source('2', 'second.pdf', two)] } });
  });
  await page.goto('/e2e/designer-cards.html?card=knowledge');
  await expect(page.getByText(WRITING, { exact: true }).first()).toBeVisible();
  for (let step = 0, idle = 0, seen = 0; step < 400 && idle < 10 && state.reads < 80; step += 1) {
    await page.clock.runFor(2000); await page.waitForTimeout(40);
    if (state.reads === seen) idle += 1; else { idle = 0; seen = state.reads; }
  }
  const stopped = state.reads;
  expect(stopped, 'it went on past 60 reads in all, until the last summary was ready').toBeGreaterThanOrEqual(70);
  await expect(page.locator('li.knowledge-source', { hasText: 'second.pdf' }).locator('summary')).toContainText('Read the summary');
  await expect(page.getByText(WRITING, { exact: true })).toHaveCount(0);
  for (let step = 0; step < 8; step += 1) { await page.clock.runFor(2000); await page.waitForTimeout(25); }
  expect(state.reads, 'and stopped once nothing is being written').toBeLessThanOrEqual(stopped + 1);
});
