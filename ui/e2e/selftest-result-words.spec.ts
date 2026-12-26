import { mkdirSync } from 'node:fs';
import { expect, test, type Page } from '@playwright/test';
import type { QualityFailure, QualityTotals, QualityView } from '../src/api/generated';
import { gates, HASH, host, review, wid } from './agent-page-fixtures';

// One finished self-test, read in every place of the agent's page that speaks of it: the header, the record line in the conversation, the test
// report beside it, the notice and the Tests page. 22 questions: 11 passed, 2 did not, 1 ran and got no verdict, 8 could not run at all.
const totals = (passed: number, failed: number, noVerdict: number, couldNotRun: number): QualityTotals =>
  ({ passed, failed, indeterminate: noVerdict, invalid: couldNotRun, incomplete: 0, could_not_run: couldNotRun, of: passed + failed + noVerdict + couldNotRun });
const now = totals(11, 2, 1, 8), before = totals(14, 0, 0, 7);
const WHY = 'the platform could not run this case: the test world cannot answer opening hours (the made-up test data has no rows for hours); this says nothing about your agent';
const missed = (name: string, patch: Partial<QualityFailure> = {}): QualityFailure => ({ id: `case-${name}`, name, source: 'client', tile: 'knowledge', difficulty: 'easy',
  result: 'failed', incomplete: false, mode: 'answer', before: 'passed', why: ['failed: "The answer names another day."'], expected_kind: 'answer', expected: [], answer: 'On Monday.', ...patch });
const gaps = Array.from({ length: 8 }, (_, index) => ({ id: `case-gap-${index}`, name: `When is shop ${index + 1} open?`, passed_before: false, why: WHY }));
const tests = [
  { id: 'case-ok', name: 'Do you deliver?', sentence: 'They ask whether we deliver.', met: true, graded: true, could_not_run: false, open: false },
  { id: 'case-Is parking free?', name: 'Is parking free?', sentence: 'They ask about parking.', met: true, graded: true, could_not_run: false, open: true },
  ...gaps.slice(0, 3).map((gap, index) => ({ id: gap.id, name: gap.name, sentence: `They ask when shop ${index + 1} is open.`, met: false, graded: false, could_not_run: true, open: true }))];
const requests = gaps.slice(0, 3).map((gap, index) => ({ id: gap.id, name: gap.name, quote: `They ask when shop ${index + 1} is open.`, outcome: 'untested' as const, criterion: null, request_own: false }));
const done = new Date().toISOString();
const quality = { report: { evaluation_id: 'e1', phase: 'completed', current: { version: HASH, totals: now, cost: { settled: 120_000, held: 0, currency: 'USD' }, active_time_s: 60, completed_at: done },
  baseline: { version: 'v1', totals: before, cost: { settled: 0, held: 0, currency: 'USD' }, active_time_s: 60, completed_at: done }, net_passes: -2, shared: 21, not_compared: 9,
  totals: now, by_source: { client: now }, by_tile: { knowledge: now }, failures: [missed('When do you close?'), missed('Who runs the shop?'),
    missed('Is parking free?', { result: 'indeterminate', why: ['cannot_tell: "It cannot be confirmed."'] })], failures_hidden: 0, regressions: [], fixed: [],
  untested: gaps, untested_tiles: [], incomplete: false, incomplete_reason: null, client_requests: requests, client_request_tests: tests,
  gates: { complete: true, safety: true, easy: false, overall: true, regressions: false, untested: false, client_requests: false, overall_percent: 80, accepted_exceptions: [], eligible: false },
  judge: { model: 'judge', calibrated: true, label: 'calibrated' }, accepted_risks: [], requires_version_approval: false },
  coverage: { untested_tiles: [], untested_evidence_settings: null } } as unknown as QualityView;
const card = review({ gates: gates({ passed: 11, of: 22, failed: 2, untested: 8, eligible: false,
  client_requests: requests.map(({ name, ...item }) => ({ ...item, question: name })), client_request_tests: tests.map(({ name, ...item }) => ({ ...item, question: name })) }),
  test: { state: 'issues', passed: 11, of: 22, failed: 2, untested: 8 } });

async function serve(page: Page, lang: 'en' | 'fa') {
  await page.addInitScript(value => localStorage.setItem('agentogami_studio_language', value), lang);
  await host(page, { review: card, current: { version: 2 } });
  await page.route('**/api/workspaces/*/quality', route => route.fulfill({ json: quality }));
  await page.route('**/api/workspaces/*/brain/transcript', route => route.fulfill({ json: { session_id: `brain:${wid}`, latest_run_id: 'run-a', messages: [
    { role: 'assistant', parts: [{ kind: 'text', text: 'Your agent is built.', id: 'run-a:0:0' }] },
    { role: 'assistant', parts: [{ kind: 'record', id: 'record:e1', record: 'self_test', at: done, version: null, count: 11, of: 22, graded: 13, untested: 8 }] }] } }));
  await page.route('**/api/workspaces/*/brain/runs/run-a', route => route.fulfill({ json: { run_id: 'run-a', status: 'completed', output: 'Your agent is built.', partial: null,
    limit_reason: null, verification_status: 'not_requested', pending_approvals: [], unresolved_operations: [], usage: { settled: { amount: 0, currency: 'USD' }, held: { amount: 0, currency: 'USD' } } } }));
}
async function picture(page: Page, name: string) {
  if (!process.env.KSHOTS_DIR) return;
  mkdirSync(process.env.KSHOTS_DIR, { recursive: true });
  await page.screenshot({ path: `${process.env.KSHOTS_DIR}/${name}.png` });
}

const WORDS = {
  en: { strip: '11 of 13 graded tests passed · 1 not graded · 8 could not run', record: 'Self-test finished: 11 of 13 graded tests passed · 1 not graded · 8 could not run',
    panel: 'of 13 graded test questions passed · 1 not graded · 8 could not run', notice: 'The self-test has finished: 11 of 13 graded tests passed · 1 not graded · 8 could not run.',
    head: '11 of 13 graded passed · 2 did not pass · 1 not graded · 8 could not run', before: '14 of 14 graded passed · 7 could not run',
    title: 'Questions the test could not run', sentence: 'The test could not run these, so they say nothing about your agent.', more: 'And 5 more, on the Tests page.',
    own: ['They ask whether we deliver. — met.', 'They ask about parking. — met. Another check of the same question did not pass or gave no result.',
      'They ask when shop 1 is open. — could not run.', 'They ask when shop 2 is open. — could not run.', 'They ask when shop 3 is open. — could not run.'],
    improve: 'Things to improve', net: ['Questions graded in both this test and the test of version v1: 12. Only these are compared.', '2 fewer passed than in version v1.', 'Questions in this test that were not in the test of version v1: 1.'] },
  fa: { strip: '۱۱ از ۱۳ آزمون ارزیابی‌شده قبول شد · ۱ ارزیابی نشد · ۸ اجرا نشد', record: 'خودآزمایی تمام شد: ۱۱ از ۱۳ آزمون ارزیابی‌شده قبول شد · ۱ ارزیابی نشد · ۸ اجرا نشد',
    panel: 'از ۱۳ پرسش آزمون ارزیابی‌شده قبول شد · ۱ ارزیابی نشد · ۸ اجرا نشد', notice: 'خودآزمایی تمام شد: ۱۱ از ۱۳ آزمون ارزیابی‌شده قبول شد · ۱ ارزیابی نشد · ۸ اجرا نشد.',
    head: '۱۱ از ۱۳ ارزیابی‌شده قبول شد · ۲ مورد قبول نشد · ۱ ارزیابی نشد · ۸ اجرا نشد', before: '۱۴ از ۱۴ ارزیابی‌شده قبول شد · ۷ اجرا نشد',
    title: 'پرسش‌هایی که آزمایش نتوانست اجرا کند', sentence: 'آزمایش نتوانست این‌ها را اجرا کند، پس چیزی دربارهٔ دستیار شما نمی‌گویند.', more: null, own: null, improve: 'چیزهایی برای بهتر شدن', net: null },
} as const;

for (const lang of ['en', 'fa'] as const) {
  const words = WORDS[lang];
  test(`a finished self-test is said with the same counts and the same words in every place (${lang})`, async ({ page }) => {
    await page.setViewportSize({ width: 1440, height: 1200 });
    await serve(page, lang);
    await page.goto(`/workspaces/${wid}/agent/design`);
    await expect(page.getByRole('region', { name: 'Where things stand' })).toContainText(words.strip);
    await expect(page.locator('.studio-record')).toContainText(words.record);
    await expect(page.locator('.needs-side')).toContainText(words.strip);
    const report = page.getByRole('region', { name: 'Test report' });
    await expect(report).toContainText(words.panel);
    await expect(page.locator('.selftest-notice')).toContainText(words.notice);
    await report.locator('summary').click();
    // the same heading and the same sentence as the Tests page
    await expect(report.getByText(words.title, { exact: true })).toBeVisible();
    await expect(report.getByText(words.sentence, { exact: true })).toBeVisible();
    if (words.more) await expect(report.getByText(words.more, { exact: true })).toBeVisible();
    const own = report.getByRole('list', { name: 'Tests written from your own words' }).getByRole('listitem');
    await expect(own).toHaveCount(5);
    if (words.own) await expect(own).toHaveText([...words.own]);
    const said = await own.allTextContents();
    await picture(page, `one-test-conversation-${lang}`);

    await page.setViewportSize({ width: 1280, height: 1700 });
    await page.goto(`/workspaces/${wid}/agent/quality`);
    const latest = page.getByRole('region', { name: 'Latest report card', exact: true });
    await expect(latest.getByRole('heading', { name: words.head, exact: true })).toBeVisible();
    await expect(page.getByRole('list', { name: 'Tests written from your own words' }).getByRole('listitem')).toHaveText(said);
    const gap = page.getByRole('region', { name: 'Questions that could not run', exact: true });
    await expect(gap.getByRole('heading', { name: words.title, exact: true })).toBeVisible();
    await expect(gap).toContainText(words.sentence);
    const compare = page.getByRole('region', { name: 'Before and after', exact: true });
    await expect(compare).toContainText(words.before);
    if (words.net) await expect(compare.locator('p')).toHaveText([...words.net]);
    // the failed questions stand under "Questions that did not pass"; no pill over a list of requests that only could not run
    await expect(latest.getByText(words.improve, { exact: true })).toHaveCount(0);
    await picture(page, `one-test-tests-page-${lang}`);
  });
}

// The same version tested twice: the page compares the two tests, and says whether the agent's answer changed or only its grade.
const again = { completed_at: done, totals: totals(12, 1, 1, 8), graded: 13, could_not_run: 0, no_grade: 0, newly_graded: 0, added: 0, dropped: 0, changed: [
  { id: 'case-When do you close?', name: 'When do you close?', before: 'passed', after: 'failed', same_answer: true },
  { id: 'case-Who runs the shop?', name: 'Who runs the shop?', before: 'passed', after: 'failed', same_answer: false },
  { id: 'case-ok', name: 'Do you deliver?', before: 'failed', after: 'passed', same_answer: null }] };
const AGAIN = {
  en: { rows: ['The previous test, same version12 of 13 graded passed · 1 not graded · 8 could not run', 'This test11 of 13 graded passed · 1 not graded · 8 could not run'],
    changed: ['When do you close?Passed in the previous test of this version, did not pass now. The agent gave the same answer; the check graded it differently.',
      'Who runs the shop?Passed in the previous test of this version, did not pass now. The agent answered differently.', 'Do you deliver?Did not pass in the previous test of this version, passed now.'],
    counted: 'Questions graded in both this test and the previous test of this version: 13. Only these are compared.', none: 'Each of these questions got the same result in both tests.', earlier: 'There is no earlier version tested' },
  fa: { rows: ['آزمایش قبلی، همین نسخه۱۲ از ۱۳ ارزیابی‌شده قبول شد · ۱ ارزیابی نشد · ۸ اجرا نشد', 'این آزمایش۱۱ از ۱۳ ارزیابی‌شده قبول شد · ۱ ارزیابی نشد · ۸ اجرا نشد'],
    changed: ['When do you close?در آزمایش قبلی همین نسخه قبول شده بود، حالا قبول نشد. دستیار همان پاسخ را داد؛ بررسی آن را متفاوت ارزیابی کرد.',
      'Who runs the shop?در آزمایش قبلی همین نسخه قبول شده بود، حالا قبول نشد. دستیار پاسخ متفاوتی داد.', 'Do you deliver?در آزمایش قبلی همین نسخه قبول نشده بود، حالا قبول شد.'],
    counted: 'پرسش‌هایی که هم در این آزمایش و هم در آزمایش قبلی همین نسخه ارزیابی شدند: ۱۳. فقط همین‌ها با هم مقایسه می‌شوند.', none: 'هر یک از این پرسش‌ها در هر دو آزمایش همان نتیجه را گرفت.', earlier: 'نسخهٔ قبلی‌ای که' },
} as const;

for (const lang of ['en', 'fa'] as const) {
  test(`two tests of one version are compared with each other, by question (${lang})`, async ({ page }) => {
    const words = AGAIN[lang];
    await page.setViewportSize({ width: 1280, height: 1700 });
    await serve(page, lang);
    let same: object = again;
    await page.route('**/api/workspaces/*/quality', route => route.fulfill({ json: { ...quality, report: { ...quality.report, baseline: null, net_passes: null, shared: null, same_version: same } } }));
    await page.goto(`/workspaces/${wid}/agent/quality`);
    const compare = page.getByRole('region', { name: 'Before and after', exact: true });
    await expect(compare.locator('ul').first().getByRole('listitem')).toHaveText([...words.rows]);
    await expect(compare.getByRole('list', { name: 'Questions with another result' }).getByRole('listitem')).toHaveText([...words.changed]);
    await expect(compare).not.toContainText(words.earlier);
    await compare.scrollIntoViewIfNeeded();
    if (process.env.KSHOTS_DIR) { mkdirSync(process.env.KSHOTS_DIR, { recursive: true }); await compare.screenshot({ path: `${process.env.KSHOTS_DIR}/same-version-${lang}.png` }); }
    same = { ...again, totals: now, changed: [] };
    await page.reload();
    await expect(compare.locator('p')).toHaveText([words.counted, words.none]);
  });
}

// A test run again on one version, of an agent that has an earlier version too: two comparisons stand under each other. Every line says which
// test it compares with, how many questions were graded in both is always said, and why the two tests graded another number of them.
const EACH = {
  en: { same: ['Questions graded in both this test and the previous test of this version: 12. Only these are compared.', 'Each of these questions got the same result in both tests.',
      'Questions graded in the previous test of this version that could not run this time: 1. The reason is under each of them below.'],
    rows: ['Before: version 1', 'Now: version 2'], net: ['Questions graded in both this test and the test of version 1: 11. Only these are compared.', '1 fewer passed than in version 1.'],
    broke: 'Passed in version 1, not now', badge: 'Passed in version 1', every: ['13 of 13 passed', '11 of 12 graded passed · 1 could not run'], vague: /passed before|than before|earlier version/i },
  fa: { same: ['پرسش‌هایی که هم در این آزمایش و هم در آزمایش قبلی همین نسخه ارزیابی شدند: ۱۲. فقط همین‌ها با هم مقایسه می‌شوند.', 'هر یک از این پرسش‌ها در هر دو آزمایش همان نتیجه را گرفت.',
      'پرسش‌هایی که در آزمایش قبلی همین نسخه ارزیابی شده بودند و این بار اجرا نشدند: ۱. دلیل هر کدام پایین‌تر زیر خود آن آمده است.'],
    rows: ['قبل: نسخهٔ ۱', 'اکنون: نسخهٔ ۲'], net: ['پرسش‌هایی که هم در این آزمایش و هم در آزمایش نسخهٔ ۱ ارزیابی شدند: ۱۱. فقط همین‌ها با هم مقایسه می‌شوند.', '۱ مورد کمتر از نسخهٔ ۱ قبول شد.'],
    broke: 'در نسخهٔ ۱ قبول بود، اکنون نه', badge: 'در نسخهٔ ۱ قبول بود', every: ['۱۳ از ۱۳ قبول شد', '۱۱ از ۱۲ ارزیابی‌شده قبول شد · ۱ اجرا نشد'], vague: /قبلاً قبول|بیشتر از قبل|کمتر از قبل/ },
} as const;
for (const lang of ['en', 'fa'] as const) {
  test(`with a test before and an earlier version, each line says which one it compares with (${lang})`, async ({ page }) => {
    const words = EACH[lang];
    await page.setViewportSize({ width: 1280, height: 1700 });
    await serve(page, lang);
    const mine = totals(11, 1, 0, 1), first = totals(12, 0, 0, 1);
    const old = 'b'.repeat(64);   // a version is a content hash; its number is the host's to say
    const report = { ...quality.report!, totals: mine, current: { ...quality.report!.current, number: 2, totals: mine },
      baseline: { ...quality.report!.baseline!, version: old, number: 1, totals: first }, net_passes: -1, shared: 13, not_compared: 2,
      failures: [missed('When do you close?')], regressions: [{ id: 'case-When do you close?', name: 'When do you close?', tile: 'knowledge', before: 'passed', after: 'failed' }],
      untested: gaps.slice(0, 1), client_requests: [], client_request_tests: null,
      same_version: { completed_at: done, totals: totals(13, 0, 0, 0), graded: 12, changed: [], could_not_run: 1, no_grade: 0, newly_graded: 0, added: 0, dropped: 0 } };
    await page.route('**/api/workspaces/*/quality', route => route.fulfill({ json: { ...quality, report } }));
    await page.goto(`/workspaces/${wid}/agent/quality`);
    const compare = page.getByRole('region', { name: 'Before and after', exact: true });
    await expect(compare.locator('p')).toHaveText([...words.same, ...words.net]);
    await expect(compare.locator('ul').first()).toContainText(words.every[0]);
    await expect(compare.locator('ul').first()).toContainText(words.every[1]);
    for (const row of words.rows) await expect(compare.getByText(row, { exact: true })).toBeVisible();
    await expect(compare.getByRole('heading', { name: words.broke, exact: true })).toBeVisible();
    await expect(page.getByRole('region', { name: 'Questions that did not pass', exact: true }).getByText(words.badge, { exact: true })).toBeVisible();
    await expect(compare).not.toContainText(words.vague);
    if (process.env.KSHOTS_DIR) { mkdirSync(process.env.KSHOTS_DIR, { recursive: true });
      await page.getByRole('region', { name: 'Questions that did not pass', exact: true }).scrollIntoViewIfNeeded();
      await page.screenshot({ path: `${process.env.KSHOTS_DIR}/both-comparisons-${lang}.png`, fullPage: true }); }
    // each other reason a question was graded in one test only has its own true sentence
    report.same_version = { ...report.same_version, could_not_run: 0, no_grade: 2, newly_graded: 3, added: 4, dropped: 5 };
    await page.reload();
    await expect(compare.locator('p')).toHaveCount(words.same.length - 1 + 4 + words.net.length);
    // a question this test added says which test it was not in, as its neighbours do
    await expect(compare.getByText(lang === 'en' ? 'Questions in this test that were not in the previous test of this version: 4.'
      : 'پرسش‌های این آزمایش که در آزمایش قبلی همین نسخه نبودند: ۴.', { exact: true })).toBeVisible();
  });
}
