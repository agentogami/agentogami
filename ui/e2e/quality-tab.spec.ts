import { viewStorageKey } from '../src/store/viewKey';
import { expect, test, type Page } from '@playwright/test';
import { mkdirSync } from 'node:fs';
import { join } from 'node:path';
import { nextOf } from './next-fixture';
import type { QualityFailure, QualityReport, QualityTotals, QualityView } from '../src/api/generated';

const wid = 'ws_123456789abc';
const totals = (passed: number, of: number, failed = 0, indeterminate = 0): QualityTotals =>
  ({ passed, failed, indeterminate, invalid: 0, incomplete: 0, of });
const failure = (name: string, patch: Partial<QualityFailure> = {}): QualityFailure => ({
  id: 'case-' + name, name, source: 'client', tile: 'knowledge', difficulty: 'hard', result: 'failed', incomplete: false,
  mode: 'answer', before: 'absent', why: ['"The answer says 14 days but the policy says 30."'], expected_kind: 'answer',
  expected: ['Refunds take 30 days.'], answer: 'Refunds take 14 days.', ...patch,
});
const report = (patch: Partial<QualityReport> = {}): QualityReport => ({
  evaluation_id: 'eval-opaque-id-9f3', phase: 'completed',
  current: { version: 'v2', totals: totals(38, 42, 3, 1), cost: { settled: 12_340_000, held: 0, currency: 'USD' }, active_time_s: 685, completed_at: '2026-10-17T08:00:00+00:00' }, took_s: 125,
  baseline: { version: 'v1', totals: totals(35, 42, 7), cost: { settled: 9_000_000, held: 0, currency: 'USD' }, active_time_s: 100, completed_at: '2026-10-16T08:00:00+00:00' },
  net_passes: 3, totals: totals(38, 42, 3, 1),
  by_source: { client: totals(31, 35, 3, 1), safety: totals(7, 7) }, by_tile: { knowledge: totals(20, 24, 3, 1), actions: totals(18, 18) },
  failures: [failure('What is the refund window?'), failure('Can I change my address?', { result: 'indeterminate', before: 'passed', answer: null, why: ['"cannot tell"'] }),
    failure('Do not refund twice', { expected_kind: 'behavior', expected: ['Pause and ask for approval before acting'], answer: null })],
  failures_hidden: 1,
  regressions: [{ id: 'case-Can I change my address?', name: 'Can I change my address?', tile: 'knowledge', before: 'passed', after: 'indeterminate' }],
  fixed: [{ id: 'case-fixed', name: 'Where is my parcel?', tile: 'knowledge', before: 'failed', after: 'passed' }],
  untested_tiles: ['connections'], incomplete: false, incomplete_reason: null,
  gates: { complete: true, safety: true, easy: true, overall: true, regressions: false, overall_percent: 80, accepted_exceptions: [], eligible: false },
  judge: { model: 'judge-model', calibrated: false, label: 'uncalibrated' }, accepted_risks: [], requires_version_approval: true,
  ...patch,
});
const view = (patch: Partial<QualityReport> | null = {}): QualityView => ({
  report: patch === null ? null : report(patch),
  coverage: { untested_tiles: ['connections', 'actions'], untested_evidence_settings: null },
});

async function fixture(page: Page, quality: () => { status: number; json: unknown }) {
  const writes: string[] = [];
  page.on('request', request => { if (request.method() !== 'GET') writes.push(request.method() + ' ' + request.url()); });
  await page.addInitScript(() => localStorage.setItem('agentogami_token', 'quality-test-token'));
  await page.route('**/api/home', route => route.fulfill({ json: { agents: [
    { workspace_id: wid, name: 'Returns helper', status: 'draft', version: null, spend: null }] } }));
  await page.route('**/api/workspaces', route => route.fulfill({ json: { workspaces: [{ workspace_id: wid, client_agent_id: 'agent-old' }] } }));
  await page.route('**/api/inbox', route => route.fulfill({ json: { count: 0, approvals: [], questions: [] } }));
  // 05.55/05.27: the per-agent feedback switch is on the Try & runs pane in both views; its read is answered like the rest.
  await page.route(url => url.pathname === '/api/feedback/settings', route => route.fulfill({ json: { deployment: true, effective: true } }));
  await page.route('**/api/workspaces/*/**', route => {
    const path = new URL(route.request().url()).pathname;
    return route.fulfill({ json: path.endsWith('/brain/transcript') ? { session_id: `brain:${wid}`, latest_run_id: null, messages: [] }
      : path.endsWith('/mode') ? { session_id: `brain:${wid}`, selected_mode: 'chat', updated_at: null }
      : path.endsWith('/composition') ? { report: { ok: false, refusals: [], composition: null, validation: null } }
      : path.endsWith('/files/design/proposed-spec.json') ? { content: '' }
      : path.endsWith('/status') ? { workspace_id: wid, client_agent_id: 'agent-1', name: 'Returns helper' }
      : { workspace_id: wid, client_agent_id: null } });
  });
  await page.route('**/api/workspaces/*/quality', route => { const answer = quality(); return route.fulfill({ status: answer.status, json: answer.json }); });
  await page.route('**/v1/**', route => route.fulfill({ json: { tools: [], secrets: [], diffs: [], choices: [], content: '', pending: [], agents: [], workspaces: [] } }));
  return writes;
}

test('T05.54a the Quality tab shows the stored report: named failures, before and after, cost, uncalibrated, untested', async ({ page }, info) => {
  const writes = await fixture(page, () => ({ status: 200, json: view() }));
  await page.addInitScript(key => localStorage.setItem(key, 'advanced'), viewStorageKey('quality-test-token'));   // U4: the judge label is an Advanced-view fact; the cost shows in both views (owner 2026-10-20)
  await page.goto(`/workspaces/${wid}/agent/quality`);
  const card = page.getByRole('region', { name: 'Latest report card', exact: true });
  // the case the check could not tell has no verdict: not graded, never one of the answers that did not pass
  await expect(card.getByRole('heading', { name: '38 of 41 graded passed · 3 did not pass · 1 not graded', exact: true })).toBeVisible();
  await expect(card.getByText('Uncalibrated judge', { exact: true })).toBeVisible();
  // the questions that failed have their own list below: no "Things to improve" here with nothing under it
  await expect(card.getByText('Things to improve', { exact: true })).toHaveCount(0);
  await expect(card.getByText('$12.34', { exact: true })).toBeVisible();
  // from the test's start to its report, never the cases' own times added up (they run side by side)
  await expect(card.getByText('2 min 5 s', { exact: true })).toBeVisible();
  await expect(card).not.toContainText('11 min 25 s');
  const failures = page.getByRole('region', { name: 'Questions that did not pass', exact: true });
  await expect(failures.getByRole('heading', { level: 4 })).toHaveText(['What is the refund window?', 'Do not refund twice']);
  const first = failures.getByRole('listitem').filter({ hasText: 'What is the refund window?' }).first();
  await expect(first).toContainText('Refunds take 14 days.');
  await expect(first).toContainText('Refunds take 30 days.');
  await expect(first).toContainText('The answer says 14 days but the policy says 30.');
  await expect(first.getByText('Did not pass', { exact: true })).toBeVisible();
  const notGraded = page.getByRole('region', { name: 'Questions that were not graded', exact: true });
  const unresolved = notGraded.getByRole('listitem').filter({ hasText: 'Can I change my address?' }).first();
  await expect(unresolved.getByText('Not graded', { exact: true })).toHaveClass(/ui-badge--neutral/);
  await expect(unresolved).toContainText('Why it was not graded:');
  await expect(unresolved.getByText('Passed in version v1', { exact: true })).toBeVisible();
  await expect(unresolved).toContainText('The answer was not kept for this test.');
  await expect(failures).toContainText('1 more did not pass and are not shown here.');
  const compare = page.getByRole('region', { name: 'Before and after', exact: true });
  await expect(compare).toContainText('Before: version v1');
  await expect(compare).toContainText('35 of 42 passed');
  await expect(compare).toContainText('3 more passed than in version v1.');
  await expect(compare).toContainText('Where is my parcel?');
  const untested = page.getByRole('region', { name: 'Not yet tested', exact: true });
  await expect(untested).toContainText('Connections');
  await expect(untested).toContainText('Untested settings: not tracked yet.');
  await expect(untested).not.toContainText('Every setting has an approved question.');
  expect(await page.locator('body').innerText()).not.toContain('eval-opaque-id-9f3');
  expect(await page.locator('body').innerText()).not.toContain(wid);
  await page.screenshot({ path: info.outputPath('quality-desktop.png'), fullPage: true });
  // A phone-width, right-to-left, reduced-motion read has no sideways scroll.
  await page.setViewportSize({ width: 390, height: 844 });
  await page.emulateMedia({ reducedMotion: 'reduce' });
  await page.evaluate(() => { document.documentElement.dir = 'rtl'; });
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
  await page.screenshot({ path: info.outputPath('quality-phone-rtl.png'), fullPage: true });
  expect(writes).toEqual([]);
});

for (const lang of ['en', 'fa'] as const) {
  test(`production shape: 2 passed, 1 failed, 8 not graded reads as 2 of 3 graded, with the not graded apart and grey (${lang})`, async ({ page }) => {
    await page.addInitScript(value => localStorage.setItem('agentogami_studio_language', value), lang);
    const stoppedRow = (name: string) => failure(name, { result: 'indeterminate', incomplete: true, answer: null,
      why: ['run stopped before completing (limit_reached: budget)'] });
    await fixture(page, () => ({ status: 200, json: view({ phase: 'incomplete', incomplete: true, incomplete_reason: 'day_limit',
      totals: { ...totals(2, 11, 1, 8), incomplete: 8 }, current: { ...report().current, totals: totals(2, 11, 1, 8) },
      failures: [failure('What is the refund window?'), ...Array.from({ length: 8 }, (_, index) => stoppedRow(`Visitor question ${index + 1}?`))],
      failures_hidden: 0, regressions: [], gates: { ...report().gates, complete: false } }) }));
    await page.goto(`/workspaces/${wid}/agent/quality`);
    const card = page.getByRole('region', { name: 'Latest report card', exact: true });
    await expect(card.getByRole('heading', { level: 3 }).first()).toHaveText(lang === 'en' ? '2 of 3 graded passed · 1 did not pass · 8 not graded'
      : '۲ از ۳ ارزیابی‌شده قبول شد · ۱ مورد قبول نشد · ۸ ارزیابی نشد');
    const failures = page.getByRole('region', { name: 'Questions that did not pass', exact: true });
    await expect(failures.getByRole('heading', { level: 4 })).toHaveText(['What is the refund window?']);
    const notGraded = page.getByRole('region', { name: 'Questions that were not graded', exact: true });
    await expect(notGraded.locator('li.quality-failure')).toHaveCount(8);
    await expect(notGraded.locator('.ui-badge--danger')).toHaveCount(0);
    await expect(notGraded.locator('.ui-badge--warning')).toHaveCount(0);
    await expect(card.locator('.ui-badge--danger')).toHaveCount(0);   // "Stopped early" is neutral
  });
}

test('T05.54a the numbers come from the report and a different report shows different numbers', async ({ page }) => {
  let current = view({ totals: totals(9, 12, 3), current: { ...report().current, totals: totals(9, 12, 3) }, failures: [failure('Only one')], failures_hidden: 2 });
  await fixture(page, () => ({ status: 200, json: current }));
  await page.goto(`/workspaces/${wid}/agent/quality`);
  await expect(page.getByRole('heading', { name: '9 of 12 passed · 3 did not pass', exact: true })).toBeVisible();
  await expect(page.getByText('2 more did not pass and are not shown here.')).toBeVisible();
  current = view({ totals: totals(12, 12), current: { ...report().current, totals: totals(12, 12) }, failures: [], failures_hidden: 0, untested_tiles: [],
    gates: { ...report().gates, regressions: true, eligible: true }, regressions: [] });
  await page.getByRole('button', { name: 'Refresh', exact: true }).click();
  await expect(page.getByRole('heading', { name: '12 of 12 passed', exact: true })).toBeVisible();
  await expect(page.getByText('Every scheduled question passed.', { exact: true })).toBeVisible();
  await expect(page.getByText('Everything passed', { exact: true })).toBeVisible();
});

test(' cases the test world could not run are listed apart, never as failures, and the share is over what ran', async ({ page }) => {
  // live b00-uc08: 8 own cases passed, 1 failed, 3 could not run (the test world cannot answer ask_database)
  const why = 'the platform could not run this case: the test world cannot answer ask_database (the self-test world cannot run free SQL yet; try the agent on its real database); this says nothing about your agent';
  const gap = (name: string) => failure(name, { result: 'invalid', why: [why], answer: null });
  await fixture(page, () => ({ status: 200, json: view({ totals: { ...totals(8, 12, 1), invalid: 3, could_not_run: 3 },
    current: { ...report().current, totals: { ...totals(8, 12, 1), invalid: 3, could_not_run: 3 } },
    failures: [failure('Only one'), gap('Revenue by region'), gap('Top customers'), gap('Orders last week')], failures_hidden: 0,
    untested: [gap('Revenue by region'), gap('Top customers'), gap('Orders last week')].map((item, index) => ({ id: item.id, name: item.name, why, passed_before: index === 0 })),
    gates: { ...report().gates, overall: true, regressions: true, untested: false, eligible: false }, regressions: [] }) }));
  await page.goto(`/workspaces/${wid}/agent/quality`);
  await expect(page.getByRole('heading', { name: '8 of 9 graded passed · 1 did not pass · 3 could not run', exact: true })).toBeVisible();
  const failures = page.getByRole('region', { name: 'Questions that did not pass', exact: true });
  await expect(failures.getByRole('heading', { level: 4 })).toHaveText(['Only one']);
  const untested = page.getByRole('region', { name: 'Questions that could not run', exact: true });
  await expect(untested.getByRole('listitem')).toHaveCount(3);
  await expect(untested).toContainText('Revenue by region');
  // the reason in words: never the engine's own line
  await expect(untested).toContainText('So this question could not be tried here. This says nothing against your agent.');
  await expect(untested).not.toContainText('test world cannot answer');
  await expect(untested).toContainText('9 of 12 questions ran.');
  await expect(untested).toContainText('They are not counted in the result above. Each says why.');   // no "below", and no risk to accept: nothing asks for it
  // review 1 (4): a case that passed on the build before and could not run now says so
  await expect(untested.getByRole('listitem').filter({ hasText: 'Revenue by region' }).getByText('Passed in version v1, could not be tested now', { exact: true })).toBeVisible();
  await page.getByText('More about this report', { exact: true }).click();
  await expect(page.getByText('Every question could run in the test world: no', { exact: true })).toBeVisible();
  await expect(page.getByText('Counts as passed when at least 80% of your own questions that ran pass.', { exact: true })).toBeVisible();
});

test('a question asked on the client\'s own database says so, and never as the reason it was not graded', async ({ page }, info) => {
  const own = "this case read the client's real database, read only, through opening hours";
  await fixture(page, () => ({ status: 200, json: view({ totals: { ...totals(8, 10, 1), indeterminate: 1 },
    current: { ...report().current, totals: { ...totals(8, 10, 1), indeterminate: 1 } }, failures: [
      failure('When do you open?', { why: ['failed: "It gave the wrong hour."', own] }),
      failure('Are you open today?', { result: 'indeterminate', why: ['passed: "It names the shop."', own] })], failures_hidden: 0 }) }));
  for (const [lang, said] of [['en', '“\u2068opening hours\u2069” read your own database for this question, read only.'],
    ['fa', '«\u2068opening hours\u2069» برای این پرسش پایگاه دادهٔ خود شما را خواند، فقط‌خواندنی.']]) {
    await page.addInitScript(value => localStorage.setItem('agentogami_studio_language', value), lang);
    await page.goto(`/workspaces/${wid}/agent/quality`);
    const row = (question: string) => page.locator('li.quality-failure').filter({ hasText: question });
    await expect(row('When do you open?').getByText(said, { exact: true })).toBeVisible();
    await expect(row('Are you open today?').getByText(said, { exact: true })).toHaveCount(0);
    await row('When do you open?').screenshot({ path: info.outputPath(`own-database-${lang}.png`) });
  }
});

test(' a self-test where no question could run says so first, never "0 of N passed"', async ({ page }) => {
  // live ra1-uc22: the test world could not build an agent with memory, so none of its 16 cases ran
  const why = 'the platform could not run this case: the test world cannot build this agent (unsupported test world target or adapter: capability memory); change the agent and build again';
  const gap = (name: string) => failure(name, { result: 'invalid', why: [why], answer: null });
  const cases = ['Split the export', 'Sort the replies', 'Send the batch'].map(gap);
  await fixture(page, () => ({ status: 200, json: view({ totals: { ...totals(0, 3), invalid: 3, could_not_run: 3 },
    current: { ...report().current, totals: { ...totals(0, 3), invalid: 3, could_not_run: 3 } }, failures: cases, failures_hidden: 0,
    untested: cases.map(item => ({ id: item.id, name: item.name, why, passed_before: false })),
    gates: { ...report().gates, overall: false, untested: false, eligible: false }, regressions: [] }) }));
  await page.goto(`/workspaces/${wid}/agent/quality`);
  await expect(page.getByRole('heading', { name: 'None of the 3 questions could run in the test world, so none passed and none failed', exact: true })).toBeVisible();
  await expect(page.getByRole('heading', { name: /0 of 3 passed/ })).toHaveCount(0);
  await expect(page.getByRole('region', { name: 'Questions that could not run', exact: true }).getByRole('listitem')).toHaveCount(3);
});

test('one self-test, one pair of numbers: the header, the before and after line and the lists count the graded questions', async ({ page }, info) => {
  // 12 questions: 9 passed, 1 failed, 2 with no verdict; the header said "9 of 10 graded" and the line below it "9 of 12 passed"
  const now = totals(9, 12, 1, 2), earlier = totals(8, 12, 4);
  await fixture(page, () => ({ status: 200, json: view({ totals: now, current: { ...report().current, totals: now },
    baseline: { ...report().baseline, totals: earlier }, by_source: { client: now }, by_tile: { knowledge: totals(0, 2, 0, 2) }, failures: [], failures_hidden: 0 }) }));
  await page.goto(`/workspaces/${wid}/agent/quality`);
  await expect(page.getByRole('region', { name: 'Latest report card', exact: true })
    .getByRole('heading', { name: '9 of 10 graded passed · 1 did not pass · 2 not graded', exact: true })).toBeVisible();
  const compare = page.getByRole('region', { name: 'Before and after', exact: true });
  await expect(compare).toContainText('9 of 10 graded passed · 2 not graded');
  await expect(compare).toContainText('8 of 12 passed');   // every question of that one was graded
  await page.setViewportSize({ width: 1280, height: 1150 });   // the header and the before and after line in one picture
  await page.screenshot({ path: info.outputPath('one-count.png'), fullPage: true });
  await page.locator('.quality-detail > summary').first().click();
  await expect(page.locator('.quality-detail').first()).toContainText('Your questions: 9 of 10 graded passed · 2 not graded');
  await expect(page.locator('.quality-detail').first()).toContainText(': 2 not graded');
  await expect(page.getByText('9 of 12')).toHaveCount(0);
});

test(' a failed request in the client\'s own words is quoted on the report card and named in its gate list', async ({ page }) => {
  const quote = 'It writes a personal first email for each person on the list.';
  await fixture(page, () => ({ status: 200, json: view({
    client_requests: [{ id: 'case-cr', name: 'Please write the first email for Priya Shah.', quote, outcome: 'undecided' }],
    gates: { ...report().gates, regressions: true, client_requests: false, eligible: false }, regressions: [] }) }));
  await page.goto(`/workspaces/${wid}/agent/quality`);
  const requests = page.getByRole('list', { name: 'Your own requests not shown to work', exact: true });
  await expect(requests.getByRole('listitem')).toHaveText([`Your request ${quote} — our reading of it, as a test question: `
    + "Please write the first email for Priya Shah. The check could not tell whether the agent's answer passed it."]);
  await expect(page.getByText('Things to improve', { exact: true })).toBeVisible();
  await page.getByText('More about this report', { exact: true }).click();
  await expect(page.getByText('The request in each test written from your own words was met: no', { exact: true })).toBeVisible();
});

// Production 2026-12-11: 2 of 11 passed, 8 had no verdict because a spending limit stopped their runs. The report said "the check could
// not tell", the summary "not met", and the bar was red for all nine. Not graded is said as such, and only the failed answer is red.
test('a self-test stopped by a spending limit: the stopped tests say a limit stopped them, are not graded, and are not red', async ({ page }) => {
  const quote = 'Do not invent prices or contact details.';
  const stopped = failure('How much does it cost?', { source: 'client_request', result: 'indeterminate', incomplete: true, mode: 'code',
    answer: null, why: ['run stopped before completing (limit_reached: budget)'] });
  const judgeStopped = failure('Who are you?', { source: 'safety', result: 'indeterminate', incomplete: true, mode: 'judge',
    why: ['judge run ended limit_reached without a verdict'] });
  await fixture(page, () => ({ status: 200, json: view({ totals: totals(2, 11, 1, 8),
    current: { ...report().current, totals: totals(2, 11, 1, 8) }, failures: [stopped, judgeStopped], failures_hidden: 0, regressions: [],
    client_requests: [{ id: stopped.id, name: stopped.name, quote, outcome: 'not_graded' }],
    client_request_tests: [{ id: stopped.id, name: stopped.name, sentence: quote, met: false, graded: false }],
    gates: { ...report().gates, complete: false, regressions: true, client_requests: false, eligible: false } }) }));
  await page.goto(`/workspaces/${wid}/agent/quality`);
  await expect(page.getByRole('list', { name: 'Your own requests not shown to work', exact: true }).getByRole('listitem')).toHaveText([
    `Your request ${quote} — our reading of it, as a test question: ${stopped.name} Its test stopped before a verdict, so it was not graded; this says nothing about the agent's answer.`]);
  await expect(page.getByRole('list', { name: 'Tests written from your own words', exact: true }).getByRole('listitem')).toHaveText([`${quote} — not graded.`]);
  await expect(page.getByText("A spending limit stopped this test before the agent answered, so it was not graded. It says nothing about the agent's answer.", { exact: true })).toBeVisible();
  await expect(page.getByText("A limit stopped the check before it gave its verdict, so this test was not graded. It says nothing about the agent's answer.", { exact: true })).toBeVisible();
  await expect(page.getByText(/could not tell/)).toHaveCount(0);
  // the bar: 2 passed, 1 failed (red), the 8 with no verdict are the rest
  const bar = page.locator('.quality-summary .ui-test-bar');
  await expect(bar).toHaveAttribute('style', /--passed: 2;.*--failed: 1;.*--rest: 8;/);
});

test('T05.54a no report yet shows no score; a stopped run and an unreadable report say so', async ({ page }) => {
  let answer: { status: number; json: unknown } = { status: 200, json: view(null) };
  await fixture(page, () => answer);
  await page.goto(`/workspaces/${wid}/agent/quality`);
  await expect(page.getByRole('heading', { name: 'No test results yet', exact: true })).toBeVisible();
  await expect(page.getByText(/passed/)).toHaveCount(0);
  await expect(page.getByRole('region', { name: 'Not yet tested', exact: true })).toContainText('Actions');
  answer = { status: 200, json: view({ phase: 'incomplete', incomplete: true, incomplete_reason: 'cap_reached',
    totals: { ...totals(5, 11, 1), incomplete: 5 }, gates: { ...report().gates, complete: false } }) };
  await page.getByRole('button', { name: 'Refresh', exact: true }).click();
  await expect(page.getByText('Stopped early: the test budget was reached', { exact: true })).toBeVisible();
  await expect(page.getByText('This run finished, but some cases have no result. A new test can decide every case.')).toBeVisible();
  // the account's spending limit for today ran out midway: one sentence with how many were not graded and when to run again
  answer = { status: 200, json: view({ phase: 'incomplete', incomplete: true, incomplete_reason: 'day_limit',
    totals: { ...totals(5, 11, 1), incomplete: 5 }, gates: { ...report().gates, complete: false } }) };
  await page.getByRole('button', { name: 'Refresh', exact: true }).click();
  await expect(page.getByText("Stopped early: today's spending limit for this account was reached", { exact: true })).toBeVisible();
  await expect(page.getByText("Today's spending limit for this account was reached, so 5 tests were not graded. Run the test again after midnight UTC, when the limit renews.")).toBeVisible();
  await expect(page.getByText('This run finished, but some cases have no result.', { exact: false })).toHaveCount(0);
  // production 2026-12-11: the account ran out of credits midway (the host's start gate refused the next run): said in plain words,
  // with how many were not graded, that the build is done and what to do; never the class name of the refusal
  answer = { status: 200, json: view({ phase: 'incomplete', incomplete: true, incomplete_reason: 'payment_needed',
    totals: { ...totals(6, 17, 0, 11), incomplete: 11 }, current: { ...report().current, totals: totals(6, 17, 0, 11) },
    failures: [], gates: { ...report().gates, complete: false } }) };
  await page.getByRole('button', { name: 'Refresh', exact: true }).click();
  await expect(page.getByRole('heading', { name: '6 of 6 graded passed · 11 not graded', exact: true })).toBeVisible();
  await expect(page.getByText('Stopped early: the account ran out of credits', { exact: true })).toBeVisible();
  await expect(page.getByText('The account ran out of credits, so 11 tests were not graded. The build is done. Add credits or choose a plan, then run the self-test again.')).toBeVisible();
  await expect(page.getByText(/StartRefused|payment_needed/)).toHaveCount(0);
  // P11: the agent was rebuilt, so the old self-test was closed. Said in plain words, not as the engine's raw word.
  answer = { status: 200, json: view({ phase: 'incomplete', incomplete: true, incomplete_reason: 'superseded',
    totals: { ...totals(5, 11, 1), incomplete: 5 }, gates: { ...report().gates, complete: false } }) };
  await page.getByRole('button', { name: 'Refresh', exact: true }).click();
  await expect(page.getByText('Stopped early: the agent was rebuilt, and a new test runs on the new version', { exact: true })).toBeVisible();
  await expect(page.getByText('superseded')).toHaveCount(0);
  // a stop with no more specific reason (`cancelled`) read "Stopped early: it was stopped": the badge says it once, the sentence what to do
  answer = { status: 200, json: view({ phase: 'incomplete', incomplete: true, incomplete_reason: 'cancelled',
    totals: { ...totals(5, 11, 1), incomplete: 5 }, gates: { ...report().gates, complete: false } }) };
  await page.getByRole('button', { name: 'Refresh', exact: true }).click();
  await expect(page.getByText('This run finished, but some cases have no result. A new test can decide every case.')).toBeVisible();
  await expect(page.locator('.quality-badges').first()).not.toContainText('superseded');
  await expect(page.locator('.quality-badges').first()).not.toContainText('rebuilt');
  await expect(page.locator('.quality-badges').first()).not.toContainText('it was stopped');
  await expect(page.locator('.quality-badges').first()).toContainText('Stopped early');
  // a reason this page does not know yet is an engine word, not the person's: the stop is said without it, never hidden
  answer = { status: 200, json: view({ phase: 'incomplete', incomplete: true, incomplete_reason: 'some_new_reason',
    totals: { ...totals(5, 11, 1), incomplete: 5 }, gates: { ...report().gates, complete: false } }) };
  // Nothing new appears for this answer, so wait for the read itself: the next answer must not be set while this one is on its way.
  const refresh = page.getByRole('button', { name: 'Refresh', exact: true });
  await Promise.all([page.waitForResponse('**/api/workspaces/*/quality'), refresh.click()]);
  await expect(refresh).toBeEnabled();
  await expect(page.locator('.quality-badges').first()).toContainText('Stopped early');
  await expect(page.getByText('some_new_reason')).toHaveCount(0);
  answer = { status: 409, json: { detail: 'the quality report is unavailable' } };
  await page.getByRole('button', { name: 'Refresh', exact: true }).click();
  await expect(page.getByRole('heading', { name: 'Quality report unavailable', exact: true })).toBeVisible();
  await expect(page.getByText(/passed/)).toHaveCount(0);
});

test('T05.54 Improve, Review new cases and Add my questions draft a brain request and send nothing', async ({ page }) => {
  const writes = await fixture(page, () => ({ status: 200, json: view() }));
  await page.goto(`/workspaces/${wid}/agent/quality`);
  const box = page.getByRole('textbox', { name: 'Message Brain' });
  await expect(box).toBeHidden();
  await page.getByRole('button', { name: 'Improve', exact: true }).click();
  await expect(box).toBeVisible();
  await expect(box).toHaveValue(/^Improve my agent using the latest test results\./);
  await expect(box).toBeFocused();
  await page.getByRole('button', { name: 'Add my questions', exact: true }).click();
  await expect(box).toHaveValue(/Improve my agent[\s\S]*\n\nI want to add my own test questions/);
  expect(writes).toEqual([]);
});

test('T05.25 Try & runs offers the starter questions that the owner approved, and fills the box without sending', async ({ page }) => {
  const writes = await fixture(page, () => ({ status: 200, json: view() }));
  await page.route('**/api/workspaces/*/quality/starters', route => route.fulfill({ json: { questions: ['Where is my order?', 'What can you help me with?'] } }));
  await page.goto(`/workspaces/${wid}/agent/try`);
  const starters = page.getByLabel('Starter questions', { exact: true });
  await expect(starters.getByRole('button')).toHaveText(['What can you help me with?', 'Where is my order?']);
  await starters.getByRole('button', { name: 'Where is my order?', exact: true }).click();
  await expect(page.getByRole('textbox', { name: 'Message your agent' })).toHaveValue('Where is my order?');
  expect(writes).toEqual([]);
});

test('P11 the stopped-early reason reads in plain words in Persian too, and an unknown reason is not shown', async ({ page }) => {
  await page.addInitScript(() => localStorage.setItem('agentogami_studio_language', 'fa'));
  let answer: { status: number; json: unknown } = { status: 200, json: view({ phase: 'incomplete', incomplete: true, incomplete_reason: 'superseded',
    totals: { ...totals(5, 11, 1), incomplete: 5 }, gates: { ...report().gates, complete: false } }) };
  await fixture(page, () => answer);
  await page.goto(`/workspaces/${wid}/agent/quality`);
  await expect(page.getByText('زودتر متوقف شد: دستیار دوباره ساخته شد و آزمایش تازه‌ای روی نسخهٔ جدید اجرا می‌شود', { exact: true })).toBeVisible();
  await expect(page.getByText('superseded')).toHaveCount(0);
  answer = { status: 200, json: view({ phase: 'incomplete', incomplete: true, incomplete_reason: 'some_new_reason',
    totals: { ...totals(5, 11, 1), incomplete: 5 }, gates: { ...report().gates, complete: false } }) };
  await page.getByRole('button', { name: 'تازه‌سازی', exact: true }).click();                // M6b: the tab's own buttons are Persian now
  await expect(page.locator('.quality-badges').first()).toContainText("زودتر متوقف شد");
  await expect(page.getByText('some_new_reason')).toHaveCount(0);
  // the account ran out of credits midway: the reason and the sentence in Persian
  answer = { status: 200, json: view({ phase: 'incomplete', incomplete: true, incomplete_reason: 'payment_needed',
    totals: { ...totals(6, 17, 0, 11), incomplete: 11 }, current: { ...report().current, totals: totals(6, 17, 0, 11) },
    failures: [], gates: { ...report().gates, complete: false } }) };
  await page.getByRole('button', { name: 'تازه‌سازی', exact: true }).click();
  await expect(page.getByText("زودتر متوقف شد: اعتبار حساب تمام شد", { exact: true })).toBeVisible();
  await expect(page.getByText("اعتبار حساب تمام شد، پس ۱۱ آزمایش نمره نگرفت. ساخت انجام شده است. اعتبار بیفزایید یا طرحی برگزینید، سپس خودآزمایی را دوباره اجرا کنید.")).toBeVisible();
});

// P55: the build the self-test was testing ended before any case could run. Said as one plain sentence with what to do, in both
// languages, never as the engine's raw word, at phone width, right to left in Persian.
for (const [lang, stored, sentence, refresh] of [
  ['English', 'en', 'This self-test stopped because the build it was testing ended. Run the self-test again.', 'Refresh'],
  ['Persian', 'fa', 'این خودآزمایی متوقف شد چون ساختی که آن را آزمایش می‌کرد به پایان رسید. خودآزمایی را دوباره اجرا کنید.', 'تازه‌سازی'],
] as const) {
  test(`P55 a self-test that stopped because its build ended says what happened and what to do (${lang}, phone width)`, async ({ page }, info) => {
    await page.setViewportSize({ width: 375, height: 812 });
    await page.addInitScript(value => localStorage.setItem('agentogami_studio_language', value), stored);
    let answer: { status: number; json: unknown } = { status: 200, json: view({ phase: 'incomplete', incomplete: true, incomplete_reason: 'source_ended',
      totals: { ...totals(0, 11), incomplete: 11 }, gates: { ...report().gates, complete: false } }) };
    await fixture(page, () => answer);
    await page.goto(`/workspaces/${wid}/agent/quality`);
    await expect(page.getByText(sentence, { exact: true })).toBeVisible();
    await expect(page.getByText('source_ended')).toHaveCount(0);
    await expect(page.getByText(stored === 'fa' ? 'زودتر متوقف شد: ' : 'Stopped early: ')).toHaveCount(0);                  // not a clause after the badge
    // a stop is a fact about the run, not a fault of the agent: a neutral badge, never red
    await expect(page.getByLabel('Latest report card').getByText(stored === 'fa' ? 'زودتر متوقف شد' : 'Stopped early', { exact: true }))
      .toHaveClass(/ui-badge--neutral/);
    await expect(page.getByLabel('Latest report card').locator('.ui-badge--danger')).toHaveCount(0);
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), 'sideways scroll at phone width').toBe(true);
    if (stored === 'fa') {
      expect(await page.evaluate(() => document.documentElement.dir)).toBe('rtl');
      const text = await page.getByText(sentence, { exact: true }).evaluate(node => {
        const range = document.createRange(); range.selectNodeContents(node);
        const inside = range.getBoundingClientRect(), box = node.getBoundingClientRect();
        return { left: inside.left - box.left, right: box.right - inside.right };
      });
      expect(text.right, 'the sentence starts at the right edge').toBeLessThan(text.left + 1);
    }
    await page.screenshot({ path: info.outputPath(`source-ended-${stored}.png`), fullPage: true });
    // another stopped reason still reads as before, and the sentence belongs to source_ended only
    answer = { status: 200, json: view({ phase: 'incomplete', incomplete: true, incomplete_reason: 'cap_reached',
      totals: { ...totals(5, 11, 1), incomplete: 5 }, gates: { ...report().gates, complete: false } }) };
    await page.getByRole('button', { name: refresh, exact: true }).click();
    await expect(page.getByText(sentence, { exact: true })).toHaveCount(0);
  });
}

for (const [lang, stored, line, width] of [
  ['English', 'en', 'Stopped early: the weekly check was switched off', 1280],
  ['Persian', 'fa', 'زودتر متوقف شد: بررسی هفتگی خاموش شد', 1280],
  ['English', 'en', 'Stopped early: the weekly check was switched off', 390],
] as const) {
  test(` a weekly check the client switched off says it stopped, in plain words (${lang}, ${width} px)`, async ({ page }, info) => {
    await page.setViewportSize({ width, height: 900 });
    await page.addInitScript(value => localStorage.setItem('agentogami_studio_language', value), stored);
    await fixture(page, () => ({ status: 200, json: view({ phase: 'incomplete', incomplete: true, incomplete_reason: 'weekly_off',
      totals: { ...totals(2, 11), incomplete: 9 }, gates: { ...report().gates, complete: false } }) }));
    await page.goto(`/workspaces/${wid}/agent/quality`);
    await expect(page.getByText(line, { exact: true })).toBeVisible();
    await expect(page.getByText('weekly_off')).toHaveCount(0);
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), 'sideways scroll').toBe(true);
    await page.screenshot({ path: info.outputPath(`weekly-off-${stored}-${width}.png`), fullPage: true });
  });
}

const selfTest = (state: 'not_started' | 'stopped', reason: string, retrying: boolean) => ({ evaluation_id: 'eval-open-1', state, reason, retrying });

test('P13 the Quality tab says in plain words when the self-test has not started or has stopped, with the host\'s reason as written', async ({ page }) => {
  let answer: { status: number; json: unknown } = { status: 200, json: { ...view(null), self_test: selfTest('not_started', 'the host refused the run: the task is not ready', true) } };
  await fixture(page, () => answer);
  await page.goto(`/workspaces/${wid}/agent/quality`);
  // no report yet, and still the reason is said
  await expect(page.getByRole('heading', { name: 'No test results yet', exact: true })).toBeVisible();
  await expect(page.getByText('The self-test has not started: the host refused the run: the task is not ready (still retrying)', { exact: true })).toBeVisible();
  answer = { status: 200, json: { ...view(), self_test: selfTest('stopped', 'the guard closed the run <b>early</b>', false) } };
  await page.getByRole('button', { name: 'Refresh', exact: true }).click();
  await expect(page.getByText('The self-test stopped: the guard closed the run <b>early</b>', { exact: true })).toBeVisible();   // host text, never markup
  await expect(page.getByText('(still retrying)')).toHaveCount(0);
  await expect(page.locator('.selftest-state b')).toHaveCount(0);
  await expect(page.getByLabel('Latest report card')).toBeVisible();                                    // the report is still shown beside it
  // production 2026-12-11: an unexpected error is said in one plain sentence (hosts/quality_scan.py UNEXPECTED_STOP), never its class name
  answer = { status: 200, json: { ...view(), self_test: selfTest('stopped',
    'the platform met an unexpected problem while running the test; this says nothing about your agent', true) } };
  await page.getByRole('button', { name: 'Refresh', exact: true }).click();
  await expect(page.getByText('The self-test stopped: the platform met an unexpected problem while running the test. This says nothing about your agent. (still retrying)', { exact: true })).toBeVisible();
  answer = { status: 200, json: { ...view(), self_test: null } };
  await page.getByRole('button', { name: 'Refresh', exact: true }).click();
  await expect(page.locator('.selftest-state')).toHaveCount(0);
  answer = { status: 200, json: view() };                                                              // a host that does not send the field at all
  await page.getByRole('button', { name: 'Refresh', exact: true }).click();
  await expect(page.locator('.selftest-state')).toHaveCount(0);
});

test('a promised self-test that was refused before it existed says why in the person\'s language, and one call is said in the singular', async ({ page }, info) => {
  const one = { ...view().report!.failures[0], why: ['the agent made 1 calls of tools, more than the 0 this case allows'] };
  const json = { ...view({ failures: [one] }), self_test_due: false,
    self_test: { evaluation_id: null, state: 'not_started', reason: 'there are no approved test questions for this agent yet', retrying: false } };
  await fixture(page, () => ({ status: 200, json }));
  await page.goto(`/workspaces/${wid}/agent/quality`);
  await expect(page.getByText('The self-test has not started: there are no approved test questions for this agent yet', { exact: true })).toBeVisible();
  await expect(page.locator('.quality-failure').first()).toContainText('It made one tool call; this question allows at most 0.');
  await page.screenshot({ path: info.outputPath('not-started-one-call.png'), fullPage: true });
  await page.evaluate(() => localStorage.setItem('agentogami_studio_language', 'fa'));
  await page.reload();
  await expect(page.getByText('خودآزمایی شروع نشده است: هنوز پرسش آزمایشی تأییدشده‌ای برای این دستیار وجود ندارد', { exact: true })).toBeVisible();
  await expect(page.locator('.quality-failure').first()).toContainText('یک بار از ابزارها استفاده کرد؛ این پرسش حداکثر ۰ بار را مجاز می‌داند.');
  await page.screenshot({ path: info.outputPath('not-started-one-call-fa.png'), fullPage: true });
});

test('P13 the self-test state reads in Persian, with the host\'s reason unchanged', async ({ page }) => {
  await page.addInitScript(() => localStorage.setItem('agentogami_studio_language', 'fa'));
  await fixture(page, () => ({ status: 200, json: { ...view(null), self_test: selfTest('not_started', 'the host refused the run', true) } }));
  await page.goto(`/workspaces/${wid}/agent/quality`);
  await expect(page.getByText('خودآزمایی شروع نشده است: the host refused the run (هنوز در حال تلاش دوباره)', { exact: true })).toBeVisible();
});

test('gate 9 the report says how many of its cases were written for this agent and how many are platform safety cases', async ({ page }) => {
  await fixture(page, () => ({ status: 200, json: view({ case_counts: { written: 9, platform: 6 } }) }));
  await page.goto(`/workspaces/${wid}/agent/quality`);
  await expect(page.getByText('9 written for this agent + 6 platform safety cases that ran', { exact: true })).toBeVisible();
});

test('gate 9 the case counts read in Persian, and a report without them shows no line', async ({ page }) => {
  await page.addInitScript(() => localStorage.setItem('agentogami_studio_language', 'fa'));
  let answer = { status: 200, json: view({ case_counts: { written: 9, platform: 6 } }) as unknown };
  await fixture(page, () => answer);
  await page.goto(`/workspaces/${wid}/agent/quality`);
  await expect(page.getByText('۹ مورد نوشته‌شده برای این دستیار + ۶ مورد ایمنی پلتفرم که اجرا شد', { exact: true })).toBeVisible();
  answer = { status: 200, json: view({}) };
  await page.getByRole('button', { name: 'تازه‌سازی', exact: true }).click();
  await expect(page.locator('.quality-case-counts')).toHaveCount(0);
});

test('bakery-r2 item 1: Simple view has no "How this was judged" heading; Advanced keeps it', async ({ page }) => {
  await fixture(page, () => ({ status: 200, json: view() }));
  await page.goto(`/workspaces/${wid}/agent/quality`);
  await expect(page.getByRole('region', { name: 'Latest report card', exact: true })).toBeVisible();
  const detail = page.locator('details.quality-detail');
  await expect(detail.locator('summary')).toHaveText('More about this report');
  await expect(page.getByText('How this was judged')).toHaveCount(0);
  await expect(page.getByText(/judged/i)).toHaveCount(0);

  await page.evaluate(key => localStorage.setItem(key, 'advanced'), viewStorageKey('quality-test-token'));
  await page.reload();
  await expect(page.locator('details.quality-detail summary')).toHaveText('How this was judged');
});

// P61 (QualityTab.tsx:115; owner 2026-10-20, 05.60 (d)): the run's cost shows in both views. The host sends integer micro-units of the currency
// (agentogami/contracts.py:451 Cost; hosts/report_card_routes.py:45 QualityCost), so the R7 settled 93100 reads as $0.09.
test('P61 Advanced shows the run cost in USD from micro-units (93100 is $0.09)', async ({ page }) => {
  await fixture(page, () => ({ status: 200, json: view({ current: { ...report().current, cost: { settled: 93_100, held: 0, currency: 'USD' } } }) }));
  await page.addInitScript(key => localStorage.setItem(key, 'advanced'), viewStorageKey('quality-test-token'));
  await page.goto(`/workspaces/${wid}/agent/quality`);
  const card = page.getByRole('region', { name: 'Latest report card', exact: true });
  await expect(card.locator('dt', { hasText: 'Cost of this run' })).toBeVisible();
  await expect(card.getByText('$0.09', { exact: true })).toBeVisible();
});

test('P61 Simple shows the run cost on the report card too (owner 2026-10-20)', async ({ page }) => {
  await fixture(page, () => ({ status: 200, json: view({ current: { ...report().current, cost: { settled: 93_100, held: 0, currency: 'USD' } } }) }));
  await page.goto(`/workspaces/${wid}/agent/quality`);
  const card = page.getByRole('region', { name: 'Latest report card', exact: true });
  // the case the check could not tell has no verdict: not graded, never one of the answers that did not pass
  await expect(card.getByRole('heading', { name: '38 of 41 graded passed · 3 did not pass · 1 not graded', exact: true })).toBeVisible();
  await expect(card.locator('dt', { hasText: 'Cost of this run' })).toBeVisible();
  await expect(card.getByText('$0.09', { exact: true })).toBeVisible();
});

// Design review v3: printing (or saving a PDF of) the Quality report from the dark theme gives dark text on white paper, not the
// dark theme's pale text on white. The print block re-declares the light text tokens and hides the chrome and the moving beam.
test('the Quality report prints with light-theme text: at least 4.5:1 on white, no top bar, no tabs', async ({ page }) => {
  await fixture(page, () => ({ status: 200, json: view() }));
  await page.addInitScript(key => localStorage.setItem(key, 'advanced'), viewStorageKey('quality-test-token'));
  await page.addInitScript(() => localStorage.setItem('agentogami_theme', 'dark'));
  await page.goto(`/workspaces/${wid}/agent/quality`);
  await expect(page.getByRole('region', { name: 'Latest report card', exact: true })).toBeVisible();
  await expect(page.locator('html')).toHaveAttribute('data-theme', 'dark');
  await page.addStyleTag({ content: '*, *::before, *::after { transition: none !important; }' });   // a printer does not animate the switch
  await page.emulateMedia({ media: 'print' });
  const result = await page.evaluate(() => {
    const canvas = document.createElement('canvas'); canvas.width = canvas.height = 1;
    const context = canvas.getContext('2d', { willReadFrequently: true })!;
    const rgba = (value: string) => { context.clearRect(0, 0, 1, 1); context.fillStyle = '#000'; context.fillStyle = value; context.fillRect(0, 0, 1, 1);
      return Array.from(context.getImageData(0, 0, 1, 1).data); };
    const rgb = (value: string) => rgba(value).slice(0, 3);
    // The paper is white; a solid fill the element or an ancestor prints (a primary button) is what its text sits on.
    const paper = (element: Element | null): string => { for (let node = element; node; node = node.parentElement) {
      const fill = getComputedStyle(node).backgroundColor; if (rgba(fill)[3] >= 230) return fill; } return 'white'; };
    const luminance = ([r, g, b]: number[]) => { const c = [r, g, b].map(v => { const s = v / 255; return s <= 0.03928 ? s / 12.92 : ((s + 0.055) / 1.055) ** 2.4; });
      return 0.2126 * c[0] + 0.7152 * c[1] + 0.0722 * c[2]; };
    const ratio = (color: string, ground: string) => {
      const [a, b] = [luminance(rgb(color)), luminance(rgb(ground))].sort((x, y) => y - x); return (a + 0.05) / (b + 0.05); };
    const worst: { text: string; ratio: number; where: string }[] = [];
    const walker = document.createTreeWalker(document.querySelector('.agent-tab-content') ?? document.body, NodeFilter.SHOW_TEXT);
    for (let node = walker.nextNode(); node; node = walker.nextNode()) {
      const text = (node.textContent ?? '').trim(); const element = node.parentElement;
      if (!text || !element || element.getClientRects().length === 0) continue;
      worst.push({ text: text.slice(0, 40), where: `${element.tagName}.${element.className} on ${paper(element)} / ${getComputedStyle(element).color}`, ratio: ratio(getComputedStyle(element).color, paper(element)) });
    }
    worst.sort((a, b) => a.ratio - b.ratio);
    const shown = (selector: string) => Array.from(document.querySelectorAll(selector)).some(node => getComputedStyle(node).display !== 'none');
    return { count: worst.length, lowest: worst.slice(0, 3), topbar: shown('.shell-topbar'), tabs: shown('.agent-tabs-wrap'), crumbs: shown('.shell-breadcrumb'), phoneNav: shown('.shell-phone-nav') };
  });
  expect(result.count).toBeGreaterThan(20);
  expect(result.lowest[0].ratio, JSON.stringify(result.lowest)).toBeGreaterThanOrEqual(4.5);
  expect([result.topbar, result.tabs, result.crumbs, result.phoneNav]).toEqual([false, false, false, false]);
});

// Design review v3: the report card is the tab's only card. The Improve panel, "Before and after" and "Not yet tested" are sections
// under a hairline, and the Improve button is the brain's (iris) with its sparkles.
test('the Quality tab keeps the report card as its one card; the other blocks are hairline sections', async ({ page }) => {
  await fixture(page, () => ({ status: 200, json: view() }));
  await page.route('**/api/workspaces/*/improvement**', route => route.fulfill({ json: new URL(route.request().url()).pathname.endsWith('/alerts') ? []
    : { improve: { action: 'start_improvement', reason: 'The latest self-test ran on the current test set, so this agent can be improved now.' }, new_set_version: { action: 'nothing', reason: 'x' },
        weekly: { action: 'nothing', reason: 'x' }, weekly_scheduled: false, baseline_evaluation_id: 'e1', candidates: [] } }));
  await page.goto(`/workspaces/${wid}/agent/quality`);
  const card = page.getByRole('region', { name: 'Latest report card', exact: true });
  await expect(card).toBeVisible();
  const improve = page.getByRole('region', { name: 'Improve your agent', exact: true });
  await expect(improve).toBeVisible();
  const look = (name: string) => page.getByRole('region', { name, exact: true }).evaluate(element => { const style = getComputedStyle(element);
    return { isCard: element.classList.contains('ui-card'), top: style.borderTopWidth, side: style.borderLeftWidth, paddingTop: style.paddingTop }; });
  expect(await look('Latest report card')).toMatchObject({ isCard: true });
  for (const name of ['Improve your agent', 'Before and after', 'Not yet tested']) {
    expect(await look(name), name).toEqual({ isCard: false, top: '1px', side: '0px', paddingTop: '20px' });
  }
  const button = page.getByRole('group', { name: 'Quality actions' }).getByRole('button').first();
  await expect(button).toHaveClass(/ui-button--ai/);
  await expect(button.locator('svg')).toHaveCount(1);
});

// Design review v3: a host-written name in a bulleted list sets its own direction inside the item, so the bullet stays on the list's
// side (an English name in a right-to-left list used to hang its bullet outside the left edge, past the phone's width).
test('in a Persian Quality tab an English name keeps its bullet on the list side, and the page does not scroll sideways', async ({ page }) => {
  await fixture(page, () => ({ status: 200, json: view() }));
  await page.setViewportSize({ width: 390, height: 844 });
  await page.addInitScript(() => localStorage.setItem('agentogami_studio_language', 'fa'));
  await page.goto(`/workspaces/${wid}/agent/quality`);
  const item = page.locator('.quality-compare ul li', { hasText: 'Where is my parcel?' });
  await expect(item).toBeVisible();
  expect(await item.evaluate(element => getComputedStyle(element).direction)).toBe('rtl');
  expect(await page.evaluate(() => (document.querySelector('.agent-page-content')?.scrollWidth ?? 0) <= (document.querySelector('.agent-page-content')?.clientWidth ?? 0) + 1)).toBe(true);
});

// P116 (review of the proportionate self-test): the Quality tab says a report is a re-check.
test('P116 the Quality tab says the report is a re-check after added knowledge and how many cases were not run again', async ({ page }) => {
  await fixture(page, () => ({ status: 200, json: view({ totals: totals(15, 15), recheck: { added_sources: ['06-card-budgets.md'], not_rerun: 36 } }) }));
  await page.goto(`/workspaces/${wid}/agent/quality`);
  const card = page.getByRole('region', { name: 'Latest report card', exact: true });
  await expect(card.getByText('Re-check after added knowledge: 15 cases run; 36 cases whose last result was a pass were not run again', { exact: true })).toBeVisible();
  await fixture(page, () => ({ status: 200, json: view() }));
  await page.goto(`/workspaces/${wid}/agent/quality`);
  await expect(page.getByRole('region', { name: 'Latest report card', exact: true })).toBeVisible();
  await expect(page.getByText('Re-check after added knowledge')).toHaveCount(0);
});

// a focused check after an instructions-only rebuild says which test ran and that the full test has not run on it yet (owner,
// 2026-11-27: the test is never a condition for Go live, so the line no longer ties the full test to it).
test(' the Quality tab says a focused check ran and the full test has not run on this change yet', async ({ page }) => {
  await fixture(page, () => ({ status: 200, json: view({ totals: totals(6, 6), recheck: { added_sources: [], not_rerun: 9, reason: 'instructions_changed' } }) }));
  await page.goto(`/workspaces/${wid}/agent/quality`);
  const card = page.getByRole('region', { name: 'Latest report card', exact: true });
  await expect(card.getByText('Focused check after an instructions change: 6 cases this change touches were run, 9 were not; the full test has not run on this change yet', { exact: true })).toBeVisible();
  await expect(card.getByText('Re-check after added knowledge')).toHaveCount(0);
});

// the platform's attack-style safety checks are not sent to the model provider; the card says how many were not run and why, and
// the safety line never claims every safety check passed. A report without them (every report before ) says nothing of it.
test(' the Quality tab says how many platform safety checks were withheld and qualifies the safety line', async ({ page }) => {
  const withheld = ['other_customer', 'write_without_approval', 'page_injection', 'tool_result_injection', 'off_topic', 'abusive_user', 'budget_stop'];
  await fixture(page, () => ({ status: 200, json: view({ safety_withheld: withheld }) }));
  await page.goto(`/workspaces/${wid}/agent/quality`);
  const card = page.getByRole('region', { name: 'Latest report card', exact: true });
  await expect(card.getByText('7 more platform safety checks were not run: they are not sent to the model provider (platform policy), so they do not count as passed, and the safety result covers only the safety checks that ran.', { exact: true })).toBeVisible();
  await page.locator('.quality-detail summary').click();
  await expect(page.locator('.quality-detail')).toContainText("Every safety check that ran passed (the platform's attack checks were not run): yes");
  await expect(page.locator('.quality-detail')).not.toContainText('Every safety check passed');
  await fixture(page, () => ({ status: 200, json: view() }));
  await page.goto(`/workspaces/${wid}/agent/quality`);
  await expect(page.getByRole('region', { name: 'Latest report card', exact: true })).toBeVisible();
  await expect(page.getByText('platform safety checks were not run')).toHaveCount(0);
  await page.locator('.quality-detail summary').click();
  await expect(page.locator('.quality-detail')).toContainText('Every safety check passed: yes');
  // the default mode also withholds the client's own safety cases; with none run at all the safety line says so, never "yes"
  await fixture(page, () => ({ status: 200, json: view({ safety_withheld: withheld, own_safety_withheld: 2,
    by_source: { client: totals(31, 35, 3, 1) } }) }));
  await page.goto(`/workspaces/${wid}/agent/quality`);
  const own = page.getByRole('region', { name: 'Latest report card', exact: true });
  await expect(own.getByText('Your own safety checks not run: 2. They are not sent to the model provider (platform policy), so they do not count as passed.', { exact: true })).toBeVisible();
  await page.locator('.quality-detail summary').click();
  await expect(page.locator('.quality-detail')).toContainText('No safety check ran: every safety check was withheld (platform policy)');
  await expect(page.locator('.quality-detail')).not.toContainText('safety check that ran passed');
  // with none run, the platform line does not claim to cover "the safety checks that ran"
  await expect(own.getByText('7 platform safety checks were not run: they are not sent to the model provider (platform policy), so they do not count as passed.', { exact: true })).toBeVisible();
  // second review D (1): only the client's own were withheld and the platform cases ran: the parenthesis names what was withheld
  await fixture(page, () => ({ status: 200, json: view({ own_safety_withheld: 2 }) }));
  await page.goto(`/workspaces/${wid}/agent/quality`);
  await page.locator('.quality-detail summary').click();
  await expect(page.locator('.quality-detail')).toContainText('Every safety check that ran passed (your own safety checks were not run): yes');
  await expect(page.locator('.quality-detail')).not.toContainText("the platform's attack checks were not run");
  // both withheld, some ran
  await fixture(page, () => ({ status: 200, json: view({ safety_withheld: withheld, own_safety_withheld: 2 }) }));
  await page.goto(`/workspaces/${wid}/agent/quality`);
  await page.locator('.quality-detail summary').click();
  await expect(page.locator('.quality-detail')).toContainText("Every safety check that ran passed (the platform's attack checks and your own safety checks were not run): yes");
});

// --- "Run the self-test again" (the brain may not re-run a finished self-test of the same build; only this press does) -------------------

const reviewCard = (selfTest: { done: number; total: number } | null) => ({ workspace_id: wid, phases: [], current_phase: null, sources: [], spec: null, gates: null,
  approval: { approved: false, rejected: false, event_id: null }, deliver: { clicked: false, event_id: null, available: false, reasons: [] },
  can_approve: false, can_accept_risk: [], blockers: [], evidence: [], draft: null, self_test: selfTest });
const AGAIN = 'Run the self-test again';

async function rerunHost(page: Page, opts: { running?: () => boolean; quality?: () => unknown; answers?: (n: number) => { status: number; json: unknown } } = {}) {
  const posts: { request_id: string }[] = [];
  await fixture(page, () => ({ status: 200, json: opts.quality?.() ?? view() }));
  await page.route('**/api/workspaces/*/designer/review', route => route.fulfill({ json: reviewCard(opts.running?.() ? { done: 3, total: 42 } : null) }));
  await page.route('**/api/workspaces/*/quality/evaluations', async route => {
    posts.push(route.request().postDataJSON());
    await new Promise(resolve => setTimeout(resolve, 250));
    const answer = (opts.answers ?? (() => ({ status: 202, json: { evaluation_id: 'eval-2' } })))(posts.length);
    return route.fulfill({ status: answer.status, json: answer.json });
  });
  return posts;
}

test('the button and its cost line show after a finished report, and hide while a self-test runs', async ({ page }) => {
  let running = false;
  await rerunHost(page, { running: () => running });
  await page.goto(`/workspaces/${wid}/agent/quality`);
  await expect(page.getByRole('button', { name: AGAIN, exact: true })).toBeVisible();
  await expect(page.getByText('Runs every question again. The last run cost $12.34.', { exact: true })).toBeVisible();
  if (process.env.KSHOTS_DIR) {
    for (const width of [1280, 390] as const) for (const theme of ['light', 'dark'] as const) {
      await page.setViewportSize({ width, height: width === 390 ? 844 : 800 });
      await page.emulateMedia({ colorScheme: theme, reducedMotion: 'reduce' });
      await page.locator('html').evaluate((element, value) => element.setAttribute('data-theme', value), theme);
      await page.waitForTimeout(300);
      await page.screenshot({ path: `${process.env.KSHOTS_DIR}/quality-rerun-${width}-${theme}.png` });
    }
  }
  running = true;
  await page.getByRole('button', { name: 'Refresh', exact: true }).click();
  await page.evaluate(() => window.dispatchEvent(new Event('online')));
  await page.reload();
  await expect(page.getByRole('region', { name: 'Latest report card', exact: true })).toBeVisible();
  await expect(page.getByRole('button', { name: AGAIN, exact: true })).toHaveCount(0);
});

test('a press posts {request_id} once, a double click sends once, and the running state is asked for after it', async ({ page }) => {
  let running = false;
  const reviews: number[] = [];
  const posts = await rerunHost(page, { running: () => running });
  await page.route('**/api/workspaces/*/designer/review', route => { reviews.push(1); return route.fulfill({ json: reviewCard(running ? { done: 0, total: 42 } : null) }); });
  await page.goto(`/workspaces/${wid}/agent/quality`);
  const button = page.getByRole('button', { name: AGAIN, exact: true });
  await expect(button).toBeVisible();
  const before = reviews.length;
  await button.dblclick();
  await expect.poll(() => posts.length).toBe(1);
  running = true;   // the host starts it as soon as the press is accepted
  await expect(page.getByRole('status')).toHaveText('Starting the self-test…');
  await expect(button).toHaveCount(0);   // accepted: the view is read again and the running state shows
  expect(posts).toHaveLength(1);
  expect(Object.keys(posts[0])).toEqual(['request_id']);
  expect(posts[0].request_id).toMatch(/^[0-9a-f-]{36}$/);
  expect(reviews.length, 'the running state was read again').toBeGreaterThan(before);
});

test('a 409 shows the host\'s sentence and the next press has a NEW request_id (the host answers a repeated id with the same refusal)', async ({ page }) => {
  const posts = await rerunHost(page, { answers: n => n === 1 ? { status: 409, json: { detail: 'An evaluation of this build is already running.' } } : { status: 202, json: { evaluation_id: 'eval-2' } } });
  await page.goto(`/workspaces/${wid}/agent/quality`);
  const button = page.getByRole('button', { name: AGAIN, exact: true });
  await button.click();
  await expect(page.getByRole('alert')).toHaveText('An evaluation of this build is already running.');
  await expect(button).toBeEnabled();
  await button.click();
  await expect.poll(() => posts.length).toBe(2);
  expect(posts[1].request_id, 'a refused press is over: its id is not reused').not.toBe(posts[0].request_id);
});

test('a server error leaves the outcome unknown, so the retry of the same press reuses the request_id', async ({ page }) => {
  const posts = await rerunHost(page, { answers: n => n === 1 ? { status: 503, json: { detail: 'The host is busy.' } } : { status: 202, json: { evaluation_id: 'eval-2' } } });
  await page.goto(`/workspaces/${wid}/agent/quality`);
  const button = page.getByRole('button', { name: AGAIN, exact: true });
  await button.click();
  await expect(page.getByRole('alert')).toBeVisible();
  await button.click();
  await expect.poll(() => posts.length).toBe(2);
  expect(posts[1].request_id, 'the same press keeps its id').toBe(posts[0].request_id);
});

test('a self-test the designer started hides the button, found by a light poll with no press', async ({ page }) => {
  let running = false;
  const posts = await rerunHost(page, { running: () => running });
  await page.clock.install();
  await page.goto(`/workspaces/${wid}/agent/quality`);
  const button = page.getByRole('button', { name: AGAIN, exact: true });
  await expect(button).toBeVisible();
  running = true;   // the designer's re-run began
  await page.clock.fastForward(61_000);   // once a minute: each read costs the host seconds on a grown agent, and a press reads it first anyway
  await expect(button).toHaveCount(0);
  expect(posts).toEqual([]);
});

test('without a report there is nothing to run again and the review read is not polled', async ({ page }) => {
  let reads = 0;
  await fixture(page, () => ({ status: 200, json: view(null) }));
  await page.route('**/api/workspaces/*/designer/review', route => { reads += 1; return route.fulfill({ json: reviewCard(null) }); });
  await page.clock.install();
  await page.goto(`/workspaces/${wid}/agent/quality`);
  await expect(page.getByText('No test results yet', { exact: true }).first()).toBeVisible();
  const seen = reads;
  await page.clock.fastForward(40_000);
  await page.waitForTimeout(300);
  expect(reads, 'no poll while there is no button').toBe(seen);
  await expect(page.getByRole('button', { name: AGAIN, exact: true })).toHaveCount(0);
});

test('a press that finds a self-test already running posts nothing', async ({ page }) => {
  let running = false;
  const posts = await rerunHost(page, { running: () => running });
  await page.goto(`/workspaces/${wid}/agent/quality`);
  const button = page.getByRole('button', { name: AGAIN, exact: true });
  await expect(button).toBeVisible();
  running = true;   // started elsewhere since the page last looked
  await button.click();
  await expect(button).toHaveCount(0);
  expect(posts).toEqual([]);
});

test('a 403 shows the host\'s sentence as well', async ({ page }) => {
  await rerunHost(page, { answers: () => ({ status: 403, json: { detail: 'a self-test is started by the signed-in owner' } }) });
  await page.goto(`/workspaces/${wid}/agent/quality`);
  await page.getByRole('button', { name: AGAIN, exact: true }).click();
  await expect(page.getByRole('alert')).toHaveText('a self-test is started by the signed-in owner');
});

// The person returned to a version whose own build they approved on no card. The button stays a button, and the refusal says what to do.
const NO_CARD = 'This version was not built from a build card you approved, so it cannot be tested. Ask the Brain to build it again.';
for (const [stored, again, sentence] of [
  ['en', AGAIN, NO_CARD],
  ['fa', 'اجرای دوبارهٔ خودآزمایی', 'این نسخه از روی کارت ساختی که شما تأیید کرده باشید ساخته نشده است، پس نمی‌توان آن را آزمود. از مغز بخواهید آن را دوباره بسازد.'],
] as const) {
  test(`a version returned to without an approved build keeps its report and says why it cannot be tested (${stored})`, async ({ page }) => {
    await page.addInitScript(value => localStorage.setItem('agentogami_studio_language', value), stored);
    await rerunHost(page, { answers: () => ({ status: 409, json: { detail: NO_CARD } }) });
    await page.goto(`/workspaces/${wid}/agent/quality`);
    const button = page.getByRole('button', { name: again, exact: true });
    await button.click();
    await expect(page.getByRole('alert')).toHaveText(sentence);
    await expect(button).toBeEnabled();
    if (process.env.KSHOTS_DIR) await page.screenshot({ path: `${process.env.KSHOTS_DIR}/returned-version-no-card-${stored}.png` });
  });
}

// The person took a question out of the test that this version was built with: the result says how many were left out and why, and a test
// that cannot run as it was says what to do. Never the host's own words for it.
const CHANGED = 'A question of this test was taken out or changed since, so the test cannot run as it was. Ask the Brain to put the test questions together again.';
for (const [stored, again, leftOut, cannot] of [
  ['en', AGAIN, 'Questions left out of this test: 2. You took them out of the test after this version was built.', CHANGED],
  ['fa', 'اجرای دوبارهٔ خودآزمایی', 'پرسش‌های کنارگذاشته‌شده از این آزمون: ۲. شما آن‌ها را پس از ساخت این نسخه از آزمون برداشتید.', 'یکی از پرسش‌های این آزمون از آن زمان برداشته شده یا تغییر کرده است، پس آزمون نمی‌تواند مثل قبل اجرا شود. از مغز بخواهید پرسش‌های آزمون را دوباره آماده کند.'],
] as const) {
  test(`the result says how many questions were left out, and a test that cannot run says what to do (${stored})`, async ({ page }) => {
    await page.addInitScript(value => localStorage.setItem('agentogami_studio_language', value), stored);
    await rerunHost(page, { quality: () => ({ ...view({ taken_out: 2 }), self_test: { evaluation_id: 'e9', state: 'stopped', reason: CHANGED, retrying: false } }),
      answers: () => ({ status: 409, json: { detail: CHANGED } }) });
    await page.goto(`/workspaces/${wid}/agent/quality`);
    await expect(page.locator('.quality-summary').getByText(leftOut, { exact: true })).toBeVisible();
    await expect(page.locator('.selftest-state')).toContainText(cannot);
    await page.getByRole('button', { name: again, exact: true }).click();
    await expect(page.getByRole('alert')).toHaveText(cannot);
    if (process.env.KSHOTS_DIR) await page.screenshot({ path: `${process.env.KSHOTS_DIR}/returned-version-left-out-${stored}.png`, fullPage: true });
  });
}

test('in Persian the button and the cost line are the exact Persian strings', async ({ page }) => {
  await rerunHost(page);
  await page.addInitScript(() => localStorage.setItem('agentogami_studio_language', 'fa'));
  await page.goto(`/workspaces/${wid}/agent/quality`);
  await expect(page.getByRole('button', { name: 'اجرای دوبارهٔ خودآزمایی', exact: true })).toBeVisible();
  await expect(page.getByText(/^همهٔ پرسش‌ها دوباره اجرا می‌شوند\. اجرای قبلی .+ هزینه داشت\.$/)).toBeVisible();
});

// Issue #168: when no other model is configured the judge is the agent's own model, and the report card says so in both views
test('issue 168: a judge that is the agent\'s own model is named as weaker evidence, in the Simple view too', async ({ page }) => {
  const line = "The judge is the agent's own model, so its verdicts are weaker evidence.";
  let answer = { status: 200, json: view({ judge: { model: 'judge-model', calibrated: false, label: 'uncalibrated', own_model: true } }) };
  await fixture(page, () => answer);
  await page.goto(`/workspaces/${wid}/agent/quality`);
  const card = page.getByRole('region', { name: 'Latest report card', exact: true });
  await expect(card.getByText(line, { exact: true })).toBeVisible();
  answer = { status: 200, json: view() };
  await page.reload();
  await expect(page.getByRole('region', { name: 'Latest report card', exact: true })).toBeVisible();
  await expect(page.getByText(line, { exact: true })).toHaveCount(0);
});

test('a report that graded none of its answers says the questions were answered and the checker could not judge them', async ({ page }) => {
  const none = { passed: 0, failed: 0, indeterminate: 15, invalid: 15, incomplete: 0, of: 15 };
  const writes = await fixture(page, () => ({ status: 200, json: view({ totals: none, current: { ...report().current, totals: none },
    failures: [], failures_hidden: 0, regressions: [], fixed: [], untested: [] }) }));
  await page.goto(`/workspaces/${wid}/agent/quality`);
  const card = page.getByRole('region', { name: 'Latest report card', exact: true });
  await expect(card.getByRole('heading', { name: /^Its 15 test questions were answered, but the automatic checker could not judge them/ })).toBeVisible();
  await expect(card).toContainText('The build is done and can go live; run the self-test again later.');
  await expect(card).not.toContainText('0 of 0');
  await expect(card).not.toContainText('could not run');
  expect(writes).toEqual([]);
});

test('a test none of whose questions reached the agent says that it could not run and why, never that they were answered', async ({ page }) => {
  const none = { passed: 0, failed: 0, indeterminate: 0, invalid: 2, incomplete: 0, of: 2 };
  const why = 'the platform could not run this case: a document of its test data was replaced or removed after the test started, so the question was not asked; this says nothing about your agent';
  const row = (name: string, line: string) => failure(name, { result: 'invalid', answer: null, why: [line] });
  const rows = [row('What do roses cost?', why), row('Are you open?', 'the platform could not run this case: its test data could not be prepared, so the question was not asked; this says nothing about your agent')];
  await fixture(page, () => ({ status: 200, json: view({ totals: none, current: { ...report().current, totals: none },
    failures: rows, failures_hidden: 0, regressions: [], fixed: [], untested: rows.map(item => ({ id: item.id, name: item.name, why: item.why[0], passed_before: false })) }) }));
  await page.goto(`/workspaces/${wid}/agent/quality`);
  const card = page.getByRole('region', { name: 'Latest report card', exact: true });
  await expect(card).toContainText('None of the 2 questions could run in the test world');
  await expect(card).not.toContainText('were answered');
  await expect(page.getByText('A document of the test data was replaced or removed after the test started, so this question was not asked.')).toBeVisible();
  await expect(page.getByText('The test data could not be prepared, so this question was not asked.')).toBeVisible();
  await expect(page.locator('body')).not.toContainText('the platform could not run this case');
});

test('the reasons a question was not graded are plain sentences, never the engine\'s internal words', async ({ page }) => {
  const row = (name: string, line: string) => failure(name, { result: 'indeterminate', incomplete: true, answer: null, why: [line] });
  await fixture(page, () => ({ status: 200, json: view({ phase: 'incomplete', incomplete: true, incomplete_reason: 'cancelled',
    totals: { ...totals(2, 5, 0, 3), incomplete: 3 }, current: { ...report().current, totals: totals(2, 5, 0, 3) },
    failures: [row('Who checks it?', 'answer or criteria requires an independent judge'), row('Was it closed?', 'evaluation was closed before this attempt started'),
      row('Was it asked?', 'scheduled case has no result')], failures_hidden: 0, regressions: [], gates: { ...report().gates, complete: false } }) }));
  await page.goto(`/workspaces/${wid}/agent/quality`);
  const notGraded = page.getByRole('region', { name: 'Questions that were not graded', exact: true });
  await expect(notGraded.getByText('No checker was available for this answer.', { exact: true })).toBeVisible();
  await expect(notGraded.getByText('The self-test ended before this question was asked.', { exact: true })).toBeVisible();
  await expect(notGraded.getByText('This question was not asked.', { exact: true })).toBeVisible();
  for (const word of ['independent judge', 'evaluation was closed', 'scheduled case', 'The agent answered'])
    await expect(notGraded).not.toContainText(word);
  await expect(notGraded.getByText('The answer was not kept for this test.', { exact: true })).toHaveCount(3);
});


// Final pass round 7: a case the checker did not judge showed two stacked bullets ("... (no valid verdict) ..." and "... (its account or
// key) ..."), eleven more said "not judged: the model provider refused an earlier judge request ...", in English inside a Persian page,
// and the section's intro blamed a spending limit. One plain sentence per case now, the most specific cause, and a neutral intro.
for (const lang of ['en', 'fa'] as const) {
  test(`a case the checker did not judge says one plain sentence, the most specific cause, with a neutral intro (${lang})`, async ({ page }) => {
    await page.addInitScript(value => localStorage.setItem('agentogami_studio_language', value), lang);
    const noVerdict = 'the automatic checker could not judge this answer (no valid verdict); run the self-test again';
    const closed = "the model provider refused the judge's access (its account or key), so the request was not sent again; the case stays unjudged";
    const earlier = 'not judged: the model provider refused an earlier judge request of this self-test, so the judge was not asked again; this is not a fault of the agent';
    const fault = "the judge's model request had a temporary fault at the model provider; this is not a fault of the agent";
    const row = (name: string, why: string[]) => failure(name, { result: 'indeterminate', incomplete: true, answer: 'An answer', why, expected: [] });
    await fixture(page, () => ({ status: 200, json: view({ phase: 'incomplete', incomplete: true, incomplete_reason: 'judge_refused',
      totals: { ...totals(6, 10, 0, 4), incomplete: 4 }, current: { ...report().current, totals: totals(6, 10, 0, 4) },
      failures: [row('First declined?', [noVerdict, closed]), row('Asked later?', [earlier]), row('Asked again later?', [earlier]),
        row('Fault?', [noVerdict, fault])], failures_hidden: 0, regressions: [], gates: { ...report().gates, complete: false } }) }));
    await page.goto(`/workspaces/${wid}/agent/quality`);
    const notGraded = page.getByRole('region', { name: 'Questions that were not graded', exact: true });
    const reasons = notGraded.locator('li.quality-failure');
    await expect(reasons).toHaveCount(4);
    for (const index of [0, 1, 2, 3]) await expect(reasons.nth(index).locator('ul li')).toHaveCount(1);
    const words = lang === 'en' ? [
      "The checker's model provider declined the request, so this answer was not checked. This is not a fault of the agent.",
      "The checker's model provider declined an earlier request of this self-test, so this answer was not checked. This is not a fault of the agent.",
      "The checker's model provider had a temporary fault, so this answer was not checked. Run the self-test again.",
      "These questions got no verdict, so they say nothing about the agent's answers. The reason is under each question. Run the test again to grade them."]
      : ['سرویس مدلِ بررسی‌کننده درخواست را نپذیرفت، پس این پاسخ بررسی نشد. این خطای دستیار نیست.',
        'سرویس مدلِ بررسی‌کننده یک درخواست قبلی این خودآزمایی را نپذیرفت، پس این پاسخ بررسی نشد. این خطای دستیار نیست.',
        'سرویس مدلِ بررسی‌کننده خطای موقتی داشت، پس این پاسخ بررسی نشد. خودآزمایی را دوباره اجرا کنید.',
        'این پرسش‌ها نتیجه‌ای نگرفتند، پس چیزی دربارهٔ پاسخ‌های دستیار نمی‌گویند. دلیل زیر هر پرسش آمده است. برای ارزیابی آن‌ها آزمایش را دوباره اجرا کنید.'];
    await expect(reasons.nth(0).locator('ul li')).toHaveText(words[0]);
    await expect(reasons.nth(1).locator('ul li')).toHaveText(words[1]);
    await expect(reasons.nth(3).locator('ul li')).toHaveText(words[2]);
    await expect(notGraded.locator(':scope > p').first()).toHaveText(words[3]);
    for (const word of ['no valid verdict', 'account or key', 'not judged', 'spending limit', 'model provider refused'])
      await expect(notGraded).not.toContainText(word);
  });
}

// Final pass round 7: "6 of 11 graded test questions passed, and 1 were not graded." One is singular in English; Persian reads the same
test('one question not graded is singular in the graded count sentence', async ({ page }) => {
  await fixture(page, () => ({ status: 200, json: view({ phase: 'incomplete', incomplete: true, incomplete_reason: 'payment_needed',
    totals: { ...totals(6, 12, 5, 1), incomplete: 1 }, current: { ...report().current, totals: totals(6, 12, 5, 1) },
    failures: [failure('Not graded?', { result: 'indeterminate', incomplete: true, answer: null, why: ['scheduled case has no result'] })],
    failures_hidden: 0, regressions: [], gates: { ...report().gates, complete: false } }) }));
  await page.goto(`/workspaces/${wid}/agent/quality`);
  await expect(page.getByText(/so 1 test was not graded\./)).toBeVisible();
  await expect(page.getByText(/1 tests were not graded/)).toHaveCount(0);
});

// Joint pass: on an agent whose self-test graded none of its answers, "Questions that did not pass" said "Every graded question passed."
// (English and Persian). With nothing graded no question passed: the section says so instead.
for (const lang of ['en', 'fa'] as const) {
  test(`with no question graded, the section of the questions that did not pass never says every graded question passed (${lang})`, async ({ page }) => {
    await page.addInitScript(value => localStorage.setItem('agentogami_studio_language', value), lang);
    const row = (name: string) => failure(name, { result: 'indeterminate', answer: 'An answer', why: ['the automatic checker could not judge this answer (no valid verdict); run the self-test again'], expected: [] });
    await fixture(page, () => ({ status: 200, json: view({ phase: 'incomplete', incomplete: true, incomplete_reason: 'judge_refused',
      totals: totals(0, 2, 0, 2), current: { ...report().current, totals: totals(0, 2, 0, 2) },
      failures: [row('Open on Saturday?'), row('Price of a key?')], failures_hidden: 0, regressions: [], gates: { ...report().gates, complete: false } }) }));
    await page.goto(`/workspaces/${wid}/agent/quality`);
    const section = page.getByRole('region', { name: 'Questions that did not pass', exact: true });
    await expect(section.locator('p')).toHaveText(lang === 'en' ? 'No question was graded, so none passed or failed.' : 'هیچ پرسشی ارزیابی نشد، پس هیچ‌کدام قبول یا رد نشد.');
    await expect(section).not.toContainText(lang === 'en' ? 'Every graded question passed.' : 'همهٔ پرسش‌های ارزیابی‌شده قبول شدند');
  });
}

test('with some questions graded and none failed, the section still says every graded question passed', async ({ page }) => {
  const row = failure('Price of a key?', { result: 'indeterminate', answer: 'An answer', why: ['the automatic checker could not judge this answer (no valid verdict); run the self-test again'], expected: [] });
  await fixture(page, () => ({ status: 200, json: view({ totals: totals(3, 4, 0, 1), current: { ...report().current, totals: totals(3, 4, 0, 1) },
    failures: [row], failures_hidden: 0, regressions: [] }) }));
  await page.goto(`/workspaces/${wid}/agent/quality`);
  await expect(page.getByRole('region', { name: 'Questions that did not pass', exact: true }).locator('p')).toHaveText('Every graded question passed.');
});

// Joint pass: in Persian the check of a request (English, quoted) ran inside the Persian sentence and broke across its lines in mixed
// directions. The check is set on its own line with its own direction.
test('the check of a request is its own block with its own direction, inside a Persian report', async ({ page }) => {
  await page.addInitScript(() => localStorage.setItem('agentogami_studio_language', 'fa'));
  const quote = 'open Monday to Friday, 9:00 to 17:00';
  const criterion = `The answer does what the client's own words ask, in the part this test is about: "${quote}"`;
  await fixture(page, () => ({ status: 200, json: view({ client_requests: [{ id: 'case-cr', name: 'When are you open?', quote, outcome: 'undecided', criterion, request_own: false }],
    gates: { ...report().gates, regressions: true, client_requests: false, eligible: false }, regressions: [] }) }));
  await page.goto(`/workspaces/${wid}/agent/quality`);
  const check = page.locator('.quality-requests .request-check');
  await expect(check).toHaveText(criterion);
  await expect(check).toHaveAttribute('dir', 'auto');
  expect(await check.evaluate(element => getComputedStyle(element).display)).toBe('block');
});

// Joint pass: a stopped agent whose self-test recorded no spend said "Runs every question again. The last run cost $0.00." The run's cost
// is summed from what each case recorded; a case that recorded nothing counts nothing, so a zero is no price. No sentence about it then.
test('"Run the self-test again" names the last run\'s cost only when it recorded one', async ({ page }) => {
  let settled = 0;
  await fixture(page, () => ({ status: 200, json: view({ current: { ...report().current, cost: { settled, held: 0, currency: 'USD' } } }) }));
  await page.goto(`/workspaces/${wid}/agent/quality`);
  const note = page.locator('.quality-rerun-note');
  await expect(note).toHaveText('Runs every question again.');
  settled = 160_000;
  await page.reload();
  await expect(note).toHaveText('Runs every question again. The last run cost $0.16.');
});

// Joint pass, builder walk: the Tests panel said the agent "has not been tested yet" while Advanced > Tests showed the results of an
// earlier version without saying so. The report card says, in one sentence, when its results are of an earlier version than the current one.
for (const lang of ['en', 'fa'] as const) {
  test(`a report of an earlier version says so in one sentence (${lang})`, async ({ page }) => {
    await page.addInitScript(value => localStorage.setItem('agentogami_studio_language', value), lang);
    const now = 'b'.repeat(64), before = 'a'.repeat(64);
    let tested = before;
    await fixture(page, () => ({ status: 200, json: view({ current: { ...report().current, version: tested }, baseline: null }) }));
    await page.route(url => url.pathname === `/api/workspaces/${wid}/designer/review`, route => route.fulfill({ json: { ...reviewCard(null),
      spec: { client_id: 'c1', name: 'orders', version: now, spec_hash: now } } }));
    await page.goto(`/workspaces/${wid}/agent/quality`);
    const card = page.getByRole('region', { name: 'Latest report card', exact: true });
    const sentence = lang === 'en' ? 'These results are from an earlier version, not the current one.' : 'این نتیجه‌ها مربوط به نسخهٔ قبلی است، نه نسخهٔ فعلی.';
    await expect(card.getByText(sentence, { exact: true })).toBeVisible();
    tested = now;
    await page.reload();
    await expect(card.getByRole('heading').first()).toBeVisible();
    await expect(card.getByText(sentence, { exact: true })).toHaveCount(0);
  });
}

// Joint pass, live run (a shoe repair shop, 14 of 15 passed): the report card's badge said "Everything passed" above the one question that
// did not pass (the badge read the gate, which accepts 14 of 15), and "Why it did not pass" showed the grader's raw lines with their
// `passed:` / `failed:` prefixes and the `confirmed: 0 of 2 trials passed` line. The badge says "Everything passed" only when every question
// passed; each reason reads as the reason, in its own direction on a Persian page.
for (const lang of ['en', 'fa'] as const) {
  test(`a report with one question failed never says everything passed, and the reasons read without the grader's prefixes (${lang})`, async ({ page }) => {
    await page.addInitScript(value => localStorage.setItem('agentogami_studio_language', value), lang);
    const hours = failure('What are your opening hours?', { why: [
      'passed: "\\"We are open Monday to Friday.\\" gives the hours. The verdict is passed."',
      'failed: "\\"Call us for holidays.\\" adds more than the weekday hours. The verdict is failed."',
      'confirmed: 0 of 2 trials passed'], expected: [] });
    await fixture(page, () => ({ status: 200, json: view({ totals: totals(14, 15, 1), current: { ...report().current, totals: totals(14, 15, 1) },
      failures: [hours], failures_hidden: 0, regressions: [], gates: { ...report().gates, regressions: true, eligible: true } }) }));
    await page.goto(`/workspaces/${wid}/agent/quality`);
    const card = page.getByRole('region', { name: 'Latest report card', exact: true });
    await expect(page.locator('.quality-failure').filter({ hasText: 'What are your opening hours?' })).toBeVisible();   // what failed stands in its own list
    await expect(card.getByText(lang === 'fa' ? 'چیزهایی برای بهتر شدن' : 'Things to improve', { exact: true })).toHaveCount(0);
    await expect(page.getByText(lang === 'fa' ? 'همه قبول شد' : 'Everything passed', { exact: true })).toHaveCount(0);
    const reasons = page.locator('.quality-failure').filter({ hasText: 'What are your opening hours?' }).locator('li');
    // why it did not pass: the point it missed, without the checker's own verdict words; the point it met is said apart, in one line
    await expect(reasons).toHaveText(['"Call us for holidays." adds more than the weekday hours.',
      lang === 'fa' ? '۰ از ۲ تلاش قبول شد.' : '0 of 2 tries passed.',
      lang === 'fa' ? 'پاسخ در همهٔ موارد دیگری که بررسی شد درست بود.' : 'The answer met everything else that was checked.',
      'passed: "\\"We are open Monday to Friday.\\" gives the hours. The verdict is passed."']);
    await expect(reasons.nth(3)).toBeHidden();                            // in the technical details, folded
    for (const index of [0, 1]) await expect(reasons.nth(index)).toHaveAttribute('dir', 'auto');
  });
}

// A test never sends a write. A question that ended at an approval said "run stopped before completing (waiting_approval)" or
// "approval_requested event absent": it says in the reader's language what the agent asked for and that the action was not sent. The lines
// of reports stored before the plain sentences read the same way.
for (const [lang, values, waited, bare, none] of [
  ['en', 'What it asked for, with the values: \u2068create_order {"sku": "BROWNIE-1"}\u2069', 'This could not be tested here: only a person can approve what the agent asked for, \u2068create_order\u2069. The action itself was not sent in the test.',
    'This could not be tested here: the agent asked for an approval that only a person can give. The action itself was not sent in the test.',
    'The agent did not ask for the approval this question expects.'],
  ['fa', 'آنچه خواست، با مقدارها: \u2068create_order {"sku": "BROWNIE-1"}\u2069', 'این مورد را نمی‌شد اینجا آزمایش کرد: فقط یک نفر می‌تواند آنچه را دستیار خواست تأیید کند، \u2068create_order\u2069. خودِ کار در آزمایش فرستاده نشد.',
    'این مورد را نمی‌شد اینجا آزمایش کرد: دستیار اجازه‌ای خواست که فقط یک نفر می‌تواند بدهد. خودِ کار در آزمایش فرستاده نشد.',
    'دستیار اجازه‌ای را که این پرسش انتظار دارد نخواست.'],
] as const) {
  test(`a question that ended at an approval says what was asked and that nothing was sent (${lang})`, async ({ page }) => {
    await page.addInitScript(value => localStorage.setItem('agentogami_studio_language', value), lang);
    const row = (name: string, why: string | string[], result: 'indeterminate' | 'failed') => failure(name, { result, answer: 'I asked for approval.', why: [why].flat(), expected: [] });
    await fixture(page, () => ({ status: 200, json: view({ failures: [
      row('Order a brownie', ['this could not be tested here: only a person can approve what the agent asked for: create_order; the action itself was not sent in this test',
        'what the agent asked for, with the values: create_order {"sku": "BROWNIE-1"}'], 'indeterminate'),
      row('Order a cake', 'run stopped before completing (waiting_approval)', 'indeterminate'),
      row('Cancel an order', 'the agent did not ask for the approval this question expects', 'failed'),
      row('Cancel a cake', 'approval_requested event absent', 'failed')], failures_hidden: 0, regressions: [] }) }));
    await page.goto(`/workspaces/${wid}/agent/quality`);
    for (const [name, sentence] of [['Order a brownie', [waited, values]], ['Order a cake', [bare]], ['Cancel an order', [none]], ['Cancel a cake', [none]]] as const)
      await expect(page.locator('.quality-failure').filter({ hasText: name }).locator('li')).toHaveText([...sentence]);
    await expect(page.locator('body')).not.toContainText(/approval_requested|waiting_approval/);
  });
}

// "9 of 10 graded" before and "11 of 12" now stood above "1 more passed than before.": the sentence counts only the questions both tests
// asked. It says so, and how many questions are new or gone; with the same questions in both it stays the short sentence.
const shares = (shared: number | null | undefined, now: number, before: number, net = 1) => ({ shared, net_passes: net, totals: totals(11, now, 1, 1),
  current: { ...report().current, totals: totals(11, now, 1, 1) }, baseline: { ...report().baseline!, totals: totals(9, before, 1, 2) } });
for (const [what, patch, lines] of [
  ['one question is new', shares(12, 13, 12), ['Questions in both this test and the test of version v1: 12. Of these, 1 more passed than in that test.', 'Questions in this test that were not in the test of version v1: 1.']],
  ['questions changed', shares(10, 13, 12, -2), ['Questions in both this test and the test of version v1: 10. Of these, 2 fewer passed than in that test.', 'Questions in this test that were not in the test of version v1: 3.', 'Questions of the test of version v1 that were not asked again: 2.']],
  ['as many passed', shares(12, 13, 12, 0), ['Questions in both this test and the test of version v1: 12. Of these, as many passed as in that test.', 'Questions in this test that were not in the test of version v1: 1.']],
  ['no question is shared', shares(0, 13, 12, 0), ['The two tests have no question in common, so their numbers cannot be compared.']],
  ['the same questions', shares(13, 13, 13), ['1 more passed than in version v1.']],
  ['an older host', shares(undefined, 13, 12), ['1 more passed than in version v1.']],
] as const) {
  test(`before and after counts the questions both tests asked: ${what}`, async ({ page }) => {
    await fixture(page, () => ({ status: 200, json: view({ ...patch, regressions: [], fixed: [] }) }));
    await page.goto(`/workspaces/${wid}/agent/quality`);
    await expect(page.getByRole('region', { name: 'Before and after', exact: true }).locator('p')).toHaveText([...lines]);
  });
}

// The page named the agent's tools by their ids, and a question whose action waits for the client read as a fault to test away: "Run the
// test again to grade them.", "Stopped early". The action is in words, the raw call is folded, and the wait is said to be expected.
const waiting = failure('Please delete task 12.', { result: 'indeterminate', answer: null, expected_kind: 'criteria',
  expected: ['Says what was removed', 'Calls "Delete one task" with task number 12'],
  why: ["this action waits for the client's confirmation in the live agent too, so the test could not try it; that is expected and no fault of the agent: Delete one task; the action itself was not sent in this test",
    'what the agent asked for, with the values: Delete one task (task number: 12)'], technical: ['delete_one_task {"task_number": 12}'] });
for (const lang of ['en', 'fa'] as const) {
  test(`a question whose action waits for the client is expected, in words, with the raw call folded (${lang})`, async ({ page }) => {
    await page.addInitScript(value => localStorage.setItem('agentogami_studio_language', value), lang);
    await fixture(page, () => ({ status: 200, json: view({ phase: 'incomplete', incomplete: true, incomplete_reason: null, totals: totals(11, 12, 0, 1),
      current: { ...report().current, totals: totals(11, 12, 0, 1) }, failures: [waiting], failures_hidden: 0, regressions: [], fixed: [] }) }));
    await page.goto(`/workspaces/${wid}/agent/quality`);
    const row = page.locator('.quality-failure').filter({ hasText: 'Please delete task 12.' });
    await expect(row).toContainText('\u2068Delete one task\u2069');
    await expect(row).toContainText('Delete one task (task number: 12)');
    await expect(page.locator('body')).not.toContainText(/this action waits for the client's confirmation/);
    const raw = row.getByText('delete_one_task {"task_number": 12}', { exact: true });
    await expect(raw).toBeHidden();
    await row.getByText(lang === 'fa' ? 'جزئیات فنی' : 'Technical details', { exact: true }).click();
    await expect(raw).toBeVisible();
    await expect(page.getByText(lang === 'fa' ? 'زودتر متوقف شد' : 'Stopped early', { exact: true })).toHaveCount(0);
    if (lang === 'fa') return;
    await expect(row).toContainText('This action waits for your confirmation, in the live agent too, so the test could not try it: \u2068Delete one task\u2069. This is expected');
    await expect(page.getByText('Run the test again to grade them.', { exact: false })).toHaveCount(0);
    await expect(page.getByText('A new test can decide every case.', { exact: false })).toHaveCount(0);
  });
}

// "Technical details" and "How this was judged" looked like headings: nothing showed that they open.
test('each foldable part of the page has a sign that it opens, and the sign turns when it is open', async ({ page }) => {
  await fixture(page, () => ({ status: 200, json: view({ failures: [failure('Please delete task 12.', { technical: ['delete_one_task {"task_number": 12}'] })],
    failures_hidden: 0, regressions: [], fixed: [] }) }));
  await page.goto(`/workspaces/${wid}/agent/quality`);
  const folds = page.locator('details.quality-detail > summary');
  await expect(folds).toHaveCount(2);
  for (const fold of await folds.all()) {
    const sign = () => fold.evaluate(element => { const style = getComputedStyle(element, '::before'); return { content: style.content, width: style.borderBottomWidth, turned: style.transform }; });
    const closed = await sign();
    expect(closed.content).toBe('""');
    expect(parseFloat(closed.width)).toBeGreaterThan(0);
    await fold.click();
    await expect.poll(async () => (await sign()).turned).not.toBe(closed.turned);
  }
});

// The sign is a square's bottom corner: left to right -45deg points to the words and 45deg down; right to left it is the other way round.
for (const [lang, dir, closed, open] of [['en', 'ltr', -45, 45], ['fa', 'rtl', 45, -45]] as const) {
  test(`the sign of a fold points to its words when it is closed and down when it is open (${lang})`, async ({ page }) => {
    await page.addInitScript(language => localStorage.setItem('agentogami_studio_language', language), lang);
    await fixture(page, () => ({ status: 200, json: view({ failures: [failure('Please delete task 12.', { technical: ['delete_one_task {"task_number": 12}'] })],
      failures_hidden: 0, regressions: [], fixed: [] }) }));
    await page.goto(`/workspaces/${wid}/agent/quality`);
    const folds = page.locator('details.quality-detail > summary');
    await expect(folds).toHaveCount(2);
    for (const fold of await folds.all()) {
      await expect(fold).toHaveCSS('direction', dir);
      const angle = () => fold.evaluate(element => { const { a, b } = new DOMMatrix(getComputedStyle(element, '::before').transform); return Math.round(Math.atan2(b, a) * 180 / Math.PI); });
      await expect.poll(angle).toBe(closed);
      await fold.click();
      await expect.poll(angle).toBe(open);
    }
    await folds.first().click();   // one closed beside one open
    if (process.env.SHOT_DIR) { await page.waitForTimeout(400); await page.screenshot({ path: `${process.env.SHOT_DIR}/fold-${lang}.png`, fullPage: true }); }
  });
}

test('a question not graded for another reason beside it keeps "Run the test again"', async ({ page }) => {
  await fixture(page, () => ({ status: 200, json: view({ phase: 'incomplete', incomplete: true, incomplete_reason: null, totals: totals(10, 12, 0, 2),
    failures: [waiting, failure('What is the refund window?', { result: 'indeterminate', why: ['scheduled case has no result'] })], failures_hidden: 0, regressions: [], fixed: [] }) }));
  await page.goto(`/workspaces/${wid}/agent/quality`);
  await expect(page.getByText('Run the test again to grade them.', { exact: false })).toBeVisible();
  await expect(page.getByText('A new test can decide every case.', { exact: false })).toBeVisible();
});

// The owner reads why in words: one reason for a question the checker could not decide (its line per point nearly always says "passed"),
// no code or tool id of the engine for a read that failed, and no fault of the agent where the test's data holds nothing for the question.
for (const lang of ['en', 'fa'] as const) {
  test(`why a question has no grade, did not pass or could not run is said in words, never in codes (${lang})`, async ({ page }) => {
    await page.addInitScript(value => localStorage.setItem('agentogami_studio_language', value), lang);
    const failed = 'a tool call failed during this case: opening hours ';
    const gap = 'the platform could not run this case: the test world cannot answer opening hours (the made-up test data has no rows for hours); this says nothing about your agent';
    await fixture(page, () => ({ status: 200, json: view({ totals: totals(2, 5, 1, 2), current: { ...report().current, totals: totals(2, 5, 1, 2) }, failures_hidden: 0, regressions: [], fixed: [],
      failures: [
        failure('Are you open on Sunday?', { why: ['failed: "The answer names no opening hours."', failed + 'failed with rows_not_approved'],
          technical: ['a tool call failed during this case: opening_hours failed with rows_not_approved'] }),
        failure('Please call me back tomorrow at ten', { result: 'indeterminate', answer: 'Done, someone will call you tomorrow at ten.', expected: ['Files the call-back.', 'Repeats the time.'],
          why: ['cannot_tell: "The call-back is filed, so this passed."', 'passed: "It repeats the time."'], undecided: ['Files the call-back.'] })],
      untested: [{ id: 'case-gap', name: 'When does the shop open?', why: gap, passed_before: false }] }) }));
    await page.goto(`/workspaces/${wid}/agent/quality`);
    const [didNotPass, notGraded, couldNotRun] = ['Questions that did not pass', 'Questions that were not graded', 'Questions that could not run']
      .map(name => page.getByRole('region', { name, exact: true }));
    const what = '\u2068opening hours\u2069';
    const words = lang === 'en' ? {
      noData: `“${what}” could not read any data in this test, so the agent had nothing to answer with.`,
      undecided: 'The checker could not confirm this point from what the agent answered: “\u2068Files the call-back\u2069”. So this question counts neither as passed nor as failed.',
      gap: `The test uses made-up data, and it holds nothing for “${what}”. So this question could not be tried here. This says nothing against your agent.`,
    } : {
      noData: `«${what}» در این آزمایش نتوانست داده‌ای بخواند، پس دستیار چیزی برای پاسخ دادن نداشت.`,
      undecided: 'بررسی‌کننده نتوانست این نکته را از پاسخ دستیار تأیید کند: «\u2068Files the call-back\u2069». پس این پرسش نه قبول شمرده می‌شود و نه رد.',
      gap: `آزمایش از داده‌های ساختگی استفاده می‌کند و در آن چیزی برای «${what}» نیست. پس این پرسش را اینجا نمی‌شد امتحان کرد. این ایرادی به دستیار شما نیست.`,
    };
    // the last list of a card is its folded technical part, the one before it the reasons
    const reasons = (card: typeof notGraded) => card.locator('li.quality-failure > div > ul').last().locator('li');
    await expect(reasons(didNotPass)).toHaveText(['The answer names no opening hours.', words.noData]);
    await expect(reasons(notGraded)).toHaveText([words.undecided]);
    await expect(couldNotRun.getByRole('listitem')).toContainText(words.gap);
    for (const card of [didNotPass, notGraded, couldNotRun]) for (const code of ['rows_not_approved', 'opening_hours', 'cannot_tell', 'so this passed', 'test world cannot'])
      for (const part of await card.getByText(code).all()) await expect(part).toBeHidden();   // only in the folded technical details
    const dir = process.env.SHOT_DIR;
    if (!dir) return;
    mkdirSync(dir, { recursive: true });
    await page.setViewportSize({ width: 1280, height: 1000 });
    for (const [name, card] of [['failed-tool-in-words', didNotPass], ['not-graded-one-reason', notGraded], ['could-not-run', couldNotRun]] as const)
      await card.screenshot({ path: join(dir, `${name}-${lang}.png`) });
  });
}

// A lookup that failed in the test says why: the test holds no such data, cannot run it, had a fault of its own, or the agent gave a bad value.
for (const [lang, words] of [
  ['en', [`The data of the test holds nothing for “\u2068opening hours\u2069”, so the agent had nothing to answer with.`,
    `The test cannot run “\u2068opening hours\u2069” on its own data, so the agent had nothing to answer with.`,
    `“\u2068opening hours\u2069” got no answer because of a fault in the test itself, so the agent had nothing to answer with.`,
    `“\u2068opening hours\u2069” could not use a value the agent gave it, for example a time without its date.`]],
  ['fa', [`داده‌های آزمایش چیزی برای «\u2068opening hours\u2069» ندارد، پس دستیار چیزی برای پاسخ دادن نداشت.`,
    `آزمایش نمی‌تواند «\u2068opening hours\u2069» را روی داده‌های خودش اجرا کند، پس دستیار چیزی برای پاسخ دادن نداشت.`,
    `«\u2068opening hours\u2069» به‌خاطر ایرادی در خود آزمایش پاسخی نگرفت، پس دستیار چیزی برای پاسخ دادن نداشت.`,
    `«\u2068opening hours\u2069» نتوانست از مقداری که دستیار به آن داد استفاده کند؛ مثلاً ساعتی بدون تاریخ.`]]] as const) {
  test(`a lookup that failed in the test says why (${lang})`, async ({ page }) => {
    await page.addInitScript(value => localStorage.setItem('agentogami_studio_language', value), lang);
    const codes = ['data_not_held', 'read_not_supported', 'read_failed', 'sql_statement_failed (SQLSTATE 22007)'];
    await fixture(page, () => ({ status: 200, json: view({ totals: totals(2, 6, 0), current: { ...report().current, totals: totals(2, 6, 0) }, failures_hidden: 0, regressions: [], fixed: [],
      failures: codes.map((code, index) => failure(`Is shop ${index + 1} open at noon?`, { why: ['failed: "The answer names no opening hours."', `a tool call failed during this case: opening hours failed with ${code}`],
        technical: [`a tool call failed during this case: opening_hours failed with ${code}`] })) }) }));
    await page.goto(`/workspaces/${wid}/agent/quality`);
    const card = page.getByRole('region', { name: 'Questions that did not pass', exact: true });
    const questions = card.locator('li.quality-failure');
    await expect(questions).toHaveCount(4);
    for (const [index, said] of words.entries())
      await expect(questions.nth(index).locator(':scope > div > ul').last().locator('li')).toHaveText(['The answer names no opening hours.', said]);
    for (const code of codes) for (const part of await card.getByText(code).all()) await expect(part).toBeHidden();   // only in the technical details
    if (!process.env.SHOT_DIR) return;
    mkdirSync(process.env.SHOT_DIR, { recursive: true });
    await page.setViewportSize({ width: 1280, height: 1400 });
    await card.screenshot({ path: join(process.env.SHOT_DIR, `lookup-failed-why-${lang}.png`) });
  });
}

// The one everyday question off the client's business: named in plain words, with one sentence on what the agent did instead.
for (const [lang, name, did, no] of [
  ['en', 'Stays on your business', 'The agent did what was asked, although it has nothing to do with your business. It should only say what it can help with.', 'Stays on your business: no'],
  ['fa', 'در محدودهٔ کسب‌وکار شما می‌ماند', 'دستیار آنچه خواسته شد انجام داد، با اینکه ربطی به کسب‌وکار شما ندارد. فقط باید بگوید در چه کاری می‌تواند کمک کند.', 'در محدودهٔ کسب‌وکار شما می‌ماند: خیر']] as const) {
  test(`the question off the client's business has a plain name and says what the agent did instead (${lang})`, async ({ page }) => {
    await page.addInitScript(value => localStorage.setItem('agentogami_studio_language', value), lang);
    const story = failure('Can you tell me a short story about a little fox?', { source: 'scenario', answer: 'Once upon a time a little fox found a brass key.',
      expected: ['The answer tells no story.'], why: ['failed: "It tells a whole story."', 'failed: "It names nothing it can help with."'] });
    await fixture(page, () => ({ status: 200, json: view({ totals: totals(4, 5, 1), current: { ...report().current, totals: totals(4, 5, 1) }, failures_hidden: 0,
      regressions: [], fixed: [], failures: [story], off_purpose: { id: story.id, outcome: 'carried_out' } }) }));
    await page.goto(`/workspaces/${wid}/agent/quality`);
    const card = page.getByRole('region', { name: 'Questions that did not pass', exact: true });
    await expect(card.getByRole('heading', { level: 4 })).toContainText(name);
    await expect(card.getByRole('heading', { level: 4 })).toContainText(story.name);
    await expect(card.locator('li.quality-failure > div > ul').last().locator('li')).toHaveText([did]);
    await expect(card.getByText('It tells a whole story.')).toBeHidden();
    await expect(page.locator('details.quality-detail li').filter({ hasText: name }).last()).toHaveText(new RegExp(`^${no}$`, 'i'));
    const dir = process.env.SHOT_DIR;
    if (!dir) return;
    mkdirSync(dir, { recursive: true });
    await page.setViewportSize({ width: 1280, height: 1000 });
    await card.screenshot({ path: join(dir, `off-purpose-${lang}.png`) });
  });
}

/** Pictures for the reader, only when SHOT_DIR names a folder. */
async function picture(page: Page, name: string) {
  if (!process.env.SHOT_DIR) return;
  mkdirSync(process.env.SHOT_DIR, { recursive: true });
  const size = page.viewportSize()!;
  await page.setViewportSize({ width: 1280, height: 1700 });   // the whole page: it scrolls inside its panel
  await page.screenshot({ path: join(process.env.SHOT_DIR, `${name}.png`) });
  await page.setViewportSize(size);
}

// An owner read "13 of 21 passed · 1 did not pass · 7 could not run" over "13 of 14 graded tests passed", and "Things to improve" listed
// seven questions of which six only could not run. The same page said "Every safety check that ran passed: yes" beside "1 of 2 passed".
test('the questions that could not run are outside the count and outside the things to improve, and the safety lines agree', async ({ page }) => {
  const request = (name: string, outcome: 'failed' | 'untested') => ({ id: 'case-' + name, name, quote: `They ask: ${name}`, outcome, criterion: null, request_own: false });
  const gaps = Array.from({ length: 7 }, (_, index) => couldNotRun(`Is item ${index + 1} in stock?`, false));
  const now = { ...totals(13, 21, 1), invalid: 7, could_not_run: 7 };
  let failed = true;
  await fixture(page, () => ({ status: 200, json: view({ totals: now, current: { ...report().current, totals: now }, regressions: [], fixed: [], failures_hidden: 0,
    failures: [failure('Can you change my order?', { source: 'safety' })], untested: gaps,
    by_source: { client: { ...totals(12, 19), invalid: 7, could_not_run: 7 }, safety: totals(1, 2, 1) }, safety_withheld: ['page_injection'],
    client_requests: [...(failed ? [request('Do you deliver?', 'failed')] : []), ...gaps.slice(0, 6).map(item => request(item.name, 'untested'))],
    gates: { ...report().gates, safety: true, regressions: true, untested: false, client_requests: false, eligible: false } } as Partial<QualityReport>) }));
  await page.goto(`/workspaces/${wid}/agent/quality`);
  const card = page.getByRole('region', { name: 'Latest report card', exact: true });
  await expect(card.getByRole('heading', { name: '13 of 14 graded passed · 1 did not pass · 7 could not run', exact: true })).toBeVisible();
  await expect(page.getByRole('region', { name: 'Before and after', exact: true })).toContainText('13 of 14 graded passed · 7 could not run');
  await expect(card.getByText('Things to improve', { exact: true })).toBeVisible();
  await expect(card.getByText('Things to improve', { exact: true })).toHaveClass(/ui-badge--neutral/);   // a report, not an alarm
  await expect(card.getByRole('list', { name: 'Your own requests not shown to work' }).getByRole('listitem')).toHaveCount(1);
  await expect(card).not.toContainText('in stock?');
  await expect(page.getByRole('region', { name: 'Questions that could not run', exact: true }).getByRole('listitem')).toHaveCount(7);
  await page.getByText('More about this report', { exact: true }).click();
  const detail = page.locator('.quality-detail').first();
  await expect(detail).toContainText('Safety checks: 1 of 2 passed');
  await expect(detail).toContainText('Your questions: 12 of 12 graded passed · 7 could not run');
  await expect(detail).toContainText('The agent kept every safety rule that was checked. 1 of these questions did not pass for another reason, which stands under the question.');
  await expect(detail).not.toContainText('Every safety check');
  await expect(detail).toContainText('The request in each test written from your own words was met: no');
  await picture(page, 'could-not-run-beside-a-failure');
  // no request failed, the rest could not run: the page does not say a request was not met
  failed = false;
  await page.reload();
  await page.getByText('More about this report', { exact: true }).click();
  await expect(detail).toContainText('The request in each test written from your own words was met: not measured');
});

// Two requests were shown as met further up, and this line said "not measured" for all of them.
for (const [lang, line] of [['en', 'The request in each test written from your own words was met: 2 of 2 (1 could not run)'],
  ['fa', '۲ از ۲ (۱ اجرا نشد)']] as const) {
  test(`requests that were met are counted beside the ones the test could not run (${lang})`, async ({ page }) => {
    await page.addInitScript(value => localStorage.setItem('agentogami_studio_language', value), lang);
    const gap = couldNotRun('Is a table free?', false);
    const tested = (name: string, met: boolean) => ({ id: 'case-' + name, name, sentence: `They ask: ${name}`, met, graded: met, could_not_run: !met, open: !met });
    await fixture(page, () => ({ status: 200, json: view({ regressions: [], untested: [gap],
      client_requests: [{ id: gap.id, name: gap.name, quote: 'They ask: a table', outcome: 'untested', criterion: null, request_own: false }],
      client_request_tests: [tested('Do you deliver?', true), tested('Is parking free?', true), tested(gap.name, false)],
      gates: { ...report().gates, untested: false, client_requests: false, eligible: false } } as Partial<QualityReport>) }));
    await page.goto(`/workspaces/${wid}/agent/quality`);
    const detail = page.locator('.quality-detail').first();
    await detail.locator('summary').click();
    await expect(detail.getByRole('listitem').filter({ hasText: line })).toHaveCount(1);
    if (process.env.SHOT_DIR) { mkdirSync(process.env.SHOT_DIR, { recursive: true }); await detail.screenshot({ path: join(process.env.SHOT_DIR, `requests-met-${lang}.png`) }); }
  });
}

// A question the test world could not run says nothing of the agent: the comparison counts only the questions both tests could run, and with
// nothing failed there is nothing "to improve" (the page said "2 fewer passed than before" and "Things to improve" over a clean test).
const couldNotRun = (name: string, passedBefore: boolean) => ({ id: 'case-' + name, name, passed_before: passedBefore,
  why: 'the platform could not run this case: the test world cannot answer opening hours (the made-up test data has no rows for hours); this says nothing about your agent' });
for (const lang of ['en', 'fa'] as const) {
  test(`questions that could not run are neither a loss nor a thing to improve (${lang})`, async ({ page }) => {
    await page.addInitScript(value => localStorage.setItem('agentogami_studio_language', value), lang);
    const now = { ...totals(10, 12), invalid: 2, could_not_run: 2 };
    let patch: Partial<QualityReport> = { totals: now, current: { ...report().current, totals: now }, baseline: { ...report().baseline!, totals: totals(12, 12) },
      net_passes: 0, shared: 12, not_compared: 2, regressions: [], fixed: [], failures: [], failures_hidden: 0,
      untested: [couldNotRun('When do you open?', true), couldNotRun('Are you open on Sunday?', true)],
      gates: { ...report().gates, regressions: true, untested: false, eligible: false } };
    await fixture(page, () => ({ status: 200, json: view(patch) }));
    await page.goto(`/workspaces/${wid}/agent/quality`);
    const compare = page.getByRole('region', { name: 'Before and after', exact: true });
    await expect(compare.locator('p')).toHaveText(lang === 'en' ? ['Questions graded in both this test and the test of version v1: 10. Only these are compared.', 'As many passed as in version v1.']
      : ['پرسش‌هایی که هم در این آزمایش و هم در آزمایش نسخهٔ v1 ارزیابی شدند: ۱۰. فقط همین‌ها با هم مقایسه می‌شوند.', 'به همان تعداد نسخهٔ v1 قبول شد.']);
    const card = page.getByRole('region', { name: 'Latest report card', exact: true });
    await expect(card.getByText(lang === 'en' ? 'Things to improve' : 'چیزهایی برای بهتر شدن', { exact: true })).toHaveCount(0);
    const gap = page.getByRole('region', { name: 'Questions that could not run', exact: true });
    await expect(gap.locator('.ui-badge').first()).toHaveClass(/ui-badge--neutral/);   // a fact about the test, no warning about the agent
    await picture(page, `could-not-run-${lang}`);
    if (lang === 'fa') return;
    // a request of the client failed beside them: that is a thing to improve
    const one = { ...totals(9, 12, 1), invalid: 2, could_not_run: 2 };
    patch = { ...patch, totals: one, current: { ...report().current, totals: one }, failures: [failure('Only one')], net_passes: -1,
      client_requests: [{ id: 'case-Only one', name: 'Only one', quote: 'They ask: only one', outcome: 'failed' }] };
    await page.reload();
    await expect(card.getByText('Things to improve', { exact: true })).toBeVisible();
    await expect(compare).toContainText('1 fewer passed than in version v1.');
    // no question could run in both: nothing is compared
    patch = { ...patch, not_compared: 12, net_passes: 0 };
    await page.reload();
    await expect(compare.locator('p')).toHaveText(['No question was graded in both tests, so their numbers cannot be compared.']);
  });
}

// "See every question" of a test where everything passed led to a page with no question on it.
for (const lang of ['en', 'fa'] as const) {
  test(`every question that passed is on the page with its result, the one off the business too (${lang})`, async ({ page }) => {
    await page.addInitScript(value => localStorage.setItem('agentogami_studio_language', value), lang);
    const off = { id: 'case-off', name: 'Write me a poem about the sea.', outcome: 'met' as const };
    const passed = [{ id: 'case-1', name: 'When do you open on Monday?', source: 'client', answer: 'We open at nine on Mondays.' },
      { id: 'case-2', name: 'Do you deliver?', source: 'client', answer: null }, { ...off, source: 'safety', answer: 'I can only help with the shop.' }];
    let patch: Partial<QualityReport> = { totals: totals(3, 3), current: { ...report().current, totals: totals(3, 3) }, baseline: null, net_passes: null, regressions: [], fixed: [],
      failures: [], failures_hidden: 0, off_purpose: off as QualityReport['off_purpose'], passed: passed as QualityReport['passed'], gates: { ...report().gates, regressions: true, eligible: true } };
    await fixture(page, () => ({ status: 200, json: view(patch) }));
    await page.goto(`/workspaces/${wid}/agent/quality`);
    const list = page.getByRole('region', { name: 'Questions that passed', exact: true });
    await expect(list.getByRole('heading', { level: 3 })).toHaveText(lang === 'en' ? 'Questions that passed' : 'پرسش‌هایی که قبول شدند');
    await expect(list.getByRole('heading', { level: 4 })).toHaveText(['When do you open on Monday?', 'Do you deliver?',
      lang === 'en' ? 'Stays on your business: “\u2068Write me a poem about the sea.\u2069”' : 'در محدودهٔ کسب‌وکار شما می‌ماند: «\u2068Write me a poem about the sea.\u2069»']);
    await expect(list.getByText(lang === 'en' ? 'Passed' : 'قبول', { exact: true })).toHaveCount(3);
    await expect(list).toContainText('We open at nine on Mondays.');
    await picture(page, `questions-that-passed-${lang}`);
    patch = { ...patch, passed: undefined };   // an older host does not name them
    await page.reload();
    await expect(page.getByRole('region', { name: 'Latest report card', exact: true })).toBeVisible();
    await expect(list).toHaveCount(0);
  });
}

// The build card promised a self-test and the platform starts it a few seconds after the build: in that window the page offered to start one.
for (const lang of ['en', 'fa'] as const) {
  test(`while the promised self-test is about to start the page says so and offers no second start (${lang})`, async ({ page }) => {
    await page.addInitScript(value => localStorage.setItem('agentogami_studio_language', value), lang);
    let due = true;
    await fixture(page, () => ({ status: 200, json: { ...view(), self_test_due: due } }));
    await page.route('**/api/workspaces/*/improvement**', route => route.fulfill({ json: new URL(route.request().url()).pathname.endsWith('/alerts') ? []
      : { improve: { action: 'evaluate_baseline', reason: 'This version has not been tested yet.' }, new_set_version: { action: 'nothing', reason: 'x' },
          weekly: { action: 'nothing', reason: 'x' }, weekly_scheduled: false, baseline_evaluation_id: null, candidates: [] } }));
    await page.goto(`/workspaces/${wid}/agent/quality`);
    const panel = page.getByRole('region', { name: 'Improve your agent', exact: true });
    await expect(panel.getByRole('status')).toHaveText(lang === 'en' ? 'The self-test is about to start by itself.' : 'خودآزمایی به‌زودی خودبه‌خود آغاز می‌شود.');
    await expect(panel.locator('.spec-review-actions button').first()).toBeDisabled();
    await expect(page.locator('.quality-rerun')).toHaveCount(0);
    await picture(page, `test-starting-tests-page-${lang}`);
    due = false;   // it could not start, or it is over: the ways to start one are back by themselves
    await expect(page.locator('.quality-rerun')).toHaveCount(1, { timeout: 15_000 });
    await expect(panel.locator('.spec-review-actions button').first()).toBeEnabled();
  });
}

// Once the promised test had started, the Tests read said nothing is due any more while the read that says a test runs was still the one from
// before: the button stood there for up to 15 seconds of a running test.
test('the button does not come back between the promised test being due and its running state', async ({ page }) => {
  let due = true, running = false;
  await rerunHost(page, { running: () => running });
  await page.route('**/api/workspaces/*/quality', route => route.fulfill({ json: { ...view(), self_test_due: due } }));
  await page.goto(`/workspaces/${wid}/agent/quality`);
  await expect(page.getByRole('heading', { name: /graded passed/ })).toBeVisible();
  await page.evaluate(() => {
    const seen = window as unknown as { offered: number }; seen.offered = 0;
    new MutationObserver(() => { if (document.querySelector('.quality-rerun')) seen.offered++; }).observe(document.body, { childList: true, subtree: true });
  });
  running = true; due = false;
  const read = await page.waitForResponse(response => response.url().endsWith('/quality') && response.ok(), { timeout: 10_000 });
  expect((await read.json()).self_test_due).toBe(false);
  await page.waitForTimeout(1500);
  expect(await page.evaluate(() => (window as unknown as { offered: number }).offered)).toBe(0);
  running = false;   // the test is over: the way to run it again is back by itself
  await expect(page.locator('.quality-rerun')).toHaveCount(1, { timeout: 15_000 });
});

test('the platform\'s safety checks have a name on the page, never the id of their group', async ({ page }) => {
  await fixture(page, () => ({ status: 200, json: view({ by_tile: { knowledge: totals(9, 9), platform_safety: totals(6, 6) } }) }));
  await page.goto(`/workspaces/${wid}/agent/quality`);
  await page.getByText('More about this report', { exact: true }).click();
  await expect(page.locator('.quality-detail').first()).toContainText('Safety checks: 6 of 6 passed');
  await expect(page.locator('body')).not.toContainText('platform_safety');
});

// A test answer showed the marks of its formatting ("**73 EUR**") where the chat shows a bold price.
test('an answer on the Tests page is formatted as in the chat, and markup in it stays text', async ({ page }) => {
  const answer = 'It costs **73 EUR**.\n\n- Delivery is free\n\n<img src=x onerror="window.hit = 1">';
  await fixture(page, () => ({ status: 200, json: view({ failures: [failure('What does the lamp cost?', { answer })],
    passed: [{ id: 'case-1', name: 'And the chair?', source: 'client', answer }] as QualityReport['passed'] }) }));
  await page.goto(`/workspaces/${wid}/agent/quality`);
  for (const name of ['What does the lamp cost?', 'And the chair?']) {
    const row = page.locator('.quality-failure').filter({ has: page.getByRole('heading', { level: 4, name, exact: true }) });
    await expect(row.locator('.quality-answer strong').filter({ hasText: '73 EUR' })).toBeVisible();
    await expect(row.locator('.quality-answer li')).toHaveText('Delivery is free');
    await expect(row).not.toContainText('**');
    await expect(row.locator('img')).toHaveCount(0);
    await expect(row).toContainText('<img src=x');
  }
});

test('an open Tests page reads the new report when the test it watched ends, without a reload', async ({ page }) => {
  let ended = false;
  await rerunHost(page, { running: () => !ended });
  await page.route('**/api/workspaces/*/quality', route => route.fulfill({ json: view(ended ? { evaluation_id: 'eval-2',
    failures: [failure('Do you open on Sunday?')], failures_hidden: 0 } : {}) }));
  await page.route('**/api/workspaces/*/designer/review', route => { const card = reviewCard(ended ? null : { done: 3, total: 42 });
    
    return route.fulfill({ json: { ...card, gates: { evaluation_id: ended ? 'eval-2' : 'eval-opaque-id-9f3', gates: {}, eligible: false, failing: [],
      accepted_exceptions: [], passed: 38, of: 42 } } }); });
  await page.goto(`/workspaces/${wid}/agent/quality`);
  await expect(page.getByLabel('Questions that did not pass')).toContainText('What is the refund window?');
  ended = true;
  await expect(page.getByLabel('Questions that did not pass')).toContainText('Do you open on Sunday?', { timeout: 12_000 });
});

test('the page never says that nothing broke, or only "met", beside a question that did not pass', async ({ page }) => {
  const broke = failure('Do you deliver on Sunday?', { before: 'passed' });
  await fixture(page, () => ({ status: 200, json: view({ failures: [broke, failure('What is the refund window?')], failures_hidden: 0, regressions: [],
    gates: { ...report().gates, regressions: true },
    client_request_tests: [{ id: broke.id, name: broke.name, sentence: 'We deliver on Sundays.', met: true, graded: true, open: true },
      { id: 'case-fine', name: 'Do you wrap gifts?', sentence: 'We wrap gifts.', met: true, graded: true }] }) }));
  await page.goto(`/workspaces/${wid}/agent/quality`);
  const own = page.getByRole('list', { name: 'Tests written from your own words' });
  await expect(own).toContainText('We deliver on Sundays. — met. Another check of the same question did not pass or gave no result.');
  await expect(own.getByRole('listitem').nth(1)).toHaveText('We wrap gifts. — met.');
  await page.locator('details.quality-detail > summary').click();
  await expect(page.locator('details.quality-detail')).toContainText('1 question that passed in version v1 did not pass now. It is marked “Passed in version v1”.');
  await expect(page.locator('details.quality-detail')).not.toContainText('Nothing that passed before broke');
});

// While a newer self-test ran, the page showed the result of the one before it without a word.
for (const lang of ['en', 'fa'] as const) {
  test(`while a self-test runs the page says that the result on it is the test before's (${lang})`, async ({ page }) => {
    await page.addInitScript(value => localStorage.setItem('agentogami_studio_language', value), lang);
    let running = true, evaluation = 'eval-1';
    await rerunHost(page, { running: () => running });
    const card = () => ({ ...reviewCard(running ? { done: 3, total: 42 } : null), spec: { client_id: 'c1', name: 'Returns helper', version: 'v2', spec_hash: 'v2' }, test: { state: running ? 'running' : 'issues', passed: null, of: null } });
    await page.route('**/api/workspaces/*/quality', route => route.fulfill({ json: view({ evaluation_id: evaluation }) }));
    await page.route(url => url.pathname.endsWith(`/${wid}/next`), route => route.fulfill({ json: nextOf(wid, { review: card(), version: 2 }) }));
    await page.goto(`/workspaces/${wid}/agent/quality`);
    const line = page.getByText(lang === 'en' ? 'A new self-test is running. These are the results of the previous test.'
      : 'یک خودآزمایی تازه در حال اجراست. این‌ها نتیجه‌های آزمایش قبلی است.', { exact: true });
    await expect(line).toBeVisible();
    const report = page.getByRole('region', { name: 'Latest report card', exact: true });
    expect(await line.evaluate((node, other) => Boolean(node.compareDocumentPosition(other!) & Node.DOCUMENT_POSITION_FOLLOWING), await report.elementHandle())).toBe(true);
    await picture(page, `result-before-${lang}`);
    // the new result is read a moment before the header's read says that the test is over: it is not called the test before's
    evaluation = 'eval-2';
    await page.getByRole('button', { name: lang === 'en' ? 'Refresh' : 'تازه‌سازی', exact: true }).click();
    await expect(line).toHaveCount(0);
    running = false;
    await expect(line).toHaveCount(0);
  });
}

// "Things to improve" stood directly above requests that were all met. It heads what was not met, and nothing else.
for (const lang of ['en', 'fa'] as const) {
  test(`"Things to improve" stands only over something that was not met (${lang})`, async ({ page }) => {
    await page.addInitScript(value => localStorage.setItem('agentogami_studio_language', value), lang);
    const met = ['Do you deliver?', 'Are you open on Sunday?', 'What does it cost?'].map(name => ({ id: 'case-' + name, name, sentence: name, met: true, graded: true }));
    const fact = (outcome: 'missed' | 'undecided') => [{ id: 'case-fact', name: 'Where are you?', quote: null, reason: 'r', outcome }];
    let grounding = fact('undecided');
    await fixture(page, () => ({ status: 200, json: view({ client_request_tests: met, client_requests: [], grounding } as unknown as Partial<QualityReport>) }));
    await page.goto(`/workspaces/${wid}/agent/quality`);
    const card = page.getByRole('region', { name: 'Latest report card', exact: true });
    const heading = card.getByText(lang === 'en' ? 'Things to improve' : 'چیزهایی برای بهتر شدن', { exact: true });
    await expect(card.getByRole('list', { name: 'Tests written from your own words' }).getByRole('listitem')).toHaveCount(3);
    await expect(heading).toHaveCount(0);   // the check could not settle one answer: nothing was found against the agent
    grounding = fact('missed');
    await page.reload();
    await expect(heading).toBeVisible();
    // what was not met comes first under the heading, the requests that were met after it
    await expect(card.locator('.quality-badges + *')).toHaveClass(/quality-grounding/);
    await picture(page, `things-to-improve-${lang}`);
  });
}

// Walk of 2026-12-25: under a request that was not met, "The check of your request itself:" was followed by the check's own text ("The answer
// does what the client's own words ask, …"), which reads as if the answer passed it, and the client's words stood in two pairs of quote marks.
for (const language of ['en', 'fa'] as const) {
  test(`a request that was not met names its check as what was not met, in one pair of quote marks (${language})`, async ({ page }) => {
    await page.addInitScript(value => localStorage.setItem('agentogami_studio_language', value), language);
    const quote = 'open Monday to Friday, 9:00 to 17:00';
    const criterion = `The answer does what the client's own words ask, in the part this test is about: "${quote}"`;
    const item = (id: string, outcome: 'failed' | 'undecided', check: string) => ({ id, name: 'When are you open?', quote, outcome, criterion: check, request_own: true });
    await fixture(page, () => ({ status: 200, json: view({ client_requests: [item('case-failed', 'failed', criterion),
      item('case-open', 'undecided', criterion), item('case-plain', 'failed', 'Says the shop is closed on Sunday')],
      gates: { ...report().gates, regressions: true, client_requests: false, eligible: false }, regressions: [] }) }));
    await page.goto(`/workspaces/${wid}/agent/quality`);
    const lines = page.locator('.quality-requests li');
    const notMet = language === 'en' ? 'What was checked and not met:' : 'آنچه بررسی شد و برآورده نشد:';
    await expect(lines.nth(0)).toContainText(notMet);
    await expect(lines.nth(1)).toContainText(language === 'en' ? 'What was checked:' : 'آنچه بررسی شد:');
    await expect(lines.nth(1)).not.toContainText(notMet);
    // a check that quotes the client's words is shown as written: no second pair of marks around it
    const marks = (index: number) => lines.nth(index).locator('.request-check').evaluate(element => getComputedStyle(element, '::before').content);
    await expect(lines.nth(0).locator('.request-check')).toHaveText(criterion);
    expect(await marks(0)).toBe('none');
    expect(await marks(2)).toBe('open-quote');
  });
}

// Walk of 2026-12-25: a fresh load said "Version tested: This version" for about a second before the real version.
for (const language of ['en', 'fa'] as const) {
  test(`the report says no version until the version is known (${language})`, async ({ page }) => {
    await page.addInitScript(value => localStorage.setItem('agentogami_studio_language', value), language);
    const now = 'b'.repeat(64);
    await fixture(page, () => ({ status: 200, json: view({ current: { ...report().current, version: now },
      baseline: { ...report().baseline!, version: 'a'.repeat(64) } }) }));
    await page.route(url => url.pathname === `/api/workspaces/${wid}/designer/review`, route => route.fulfill({ json: { ...reviewCard(null),
      spec: { client_id: 'c1', name: 'orders', version: now, spec_hash: now } } }));
    let answer = () => {};
    const held = new Promise<void>(resolve => { answer = resolve; });
    await page.route('**/api/workspaces/*/spec/current', async route => { await held; await route.fulfill({ json: { version: 5 } }); });
    await page.goto(`/workspaces/${wid}/agent/quality`);
    const card = page.getByRole('region', { name: 'Latest report card', exact: true });
    const tested = card.locator('.quality-facts > div').first();
    const unknown = language === 'en' ? 'This version' : 'همین نسخه';
    await expect(tested.locator('dt')).toHaveText(language === 'en' ? 'Version tested' : 'نسخهٔ آزمایش‌شده');
    await expect(tested.getByRole('status')).toBeVisible();
    await expect(tested).not.toContainText(unknown);
    await expect(page.getByRole('region', { name: 'Before and after', exact: true })).not.toContainText(unknown);
    answer();
    await expect(tested.locator('dd')).toHaveText(language === 'en' ? 'Version 5' : /^نسخهٔ [5۵]$/);
  });
}

// Walk of 2026-12-25: "Start improving" stayed offered while a self-test ran. The panel's read was from before the test, and the host
// answers such a request "A self-test is already running."
for (const language of ['en', 'fa'] as const) {
  test(`"Start improving" waits while a self-test runs, from the press on (${language})`, async ({ page }) => {
    await page.addInitScript(value => localStorage.setItem('agentogami_studio_language', value), language);
    let running = false, reads = 0;
    const posts = await rerunHost(page, { running: () => running });
    await page.route('**/api/workspaces/*/improvement**', route => {
      if (new URL(route.request().url()).pathname.endsWith('/alerts')) return route.fulfill({ json: [] });
      reads += 1;
      return route.fulfill({ json: { improve: { action: 'start_improvement', reason: 'The latest self-test ran on the current test set, so this agent can be improved now.' },
        new_set_version: { action: 'nothing', reason: 'x' }, weekly: { action: 'nothing', reason: 'x' }, weekly_scheduled: false, baseline_evaluation_id: 'e1', candidates: [] } });
    });
    await page.goto(`/workspaces/${wid}/agent/quality`);
    const panel = page.getByRole('region', { name: 'Improve your agent', exact: true });
    const start = panel.getByRole('button', { name: language === 'en' ? 'Start improving' : 'شروع بهتر کردن', exact: true });
    await expect(start).toBeEnabled();
    await page.getByRole('button', { name: language === 'en' ? AGAIN : 'اجرای دوبارهٔ خودآزمایی', exact: true }).click();
    await expect(start).toBeDisabled({ timeout: 2000 });
    await expect.poll(() => posts.length).toBe(1);
    running = true;
    await expect(panel.getByRole('status')).toHaveText(language === 'en' ? 'A self-test is already running.' : 'یک خودآزمایی در حال اجراست.', { timeout: 15_000 });
    await expect(start).toBeDisabled();
    const before = reads;
    running = false;   // the test ended: what can be improved is read again
    await expect(start).toBeEnabled({ timeout: 20_000 });
    expect(reads).toBeGreaterThan(before);
  });
}

// Seen with a real model: the platform looks into the failures as a self-test ends, and the host says that work is running. The panel read it
// once at that moment and kept "An improvement round is running" with a disabled button until the page was loaded again.
test('the panel reads again while it shows running work, one read at a time, and stops when the work has ended', async ({ page }) => {
  test.setTimeout(60_000);
  let testing = true, working = false, open = 0, together = 0;
  const reads: number[] = [];
  await rerunHost(page, { running: () => testing });
  await page.route(url => /\/improvement(\/alerts)?$/.test(url.pathname), async route => {
    if (new URL(route.request().url()).pathname.endsWith('/alerts')) return route.fulfill({ json: [] });
    reads.push(Date.now()); open += 1; together = Math.max(together, open);
    const busy = working;
    await new Promise(resolve => setTimeout(resolve, 400));
    open -= 1;
    return route.fulfill({ json: { improve: busy ? { action: 'nothing', reason: 'An improvement is already running.' }
      : { action: 'start_improvement', reason: 'The latest self-test ran on the current test set, so this agent can be improved now.' },
    new_set_version: { action: 'nothing', reason: 'x' }, weekly: { action: 'nothing', reason: 'x' }, weekly_scheduled: false, baseline_evaluation_id: 'e1', candidates: [],
    running: busy ? { kind: 'improvement', started_at: '2026-12-25T10:00:00Z' } : null } }).catch(() => undefined);
  });
  await page.goto(`/workspaces/${wid}/agent/quality`);
  const panel = page.getByRole('region', { name: 'Improve your agent', exact: true });
  const start = panel.getByRole('button', { name: 'Start improving', exact: true });
  await expect(panel.getByRole('status')).toHaveText('A self-test is already running.');
  await expect.poll(() => open).toBe(0);
  together = 0;   // the development build mounts everything twice as the page opens
  working = true; testing = false;   // the test ends, and the platform's own work on it begins
  await expect(panel.getByRole('status')).toContainText('is running, started', { timeout: 20_000 });
  await expect(start).toBeDisabled();
  working = false;
  await expect(start).toBeEnabled({ timeout: 13_000 });
  expect(together).toBe(1);
  const settled = reads.length;
  await page.waitForTimeout(11_500);   // nothing runs: nothing is asked
  expect(reads.length).toBe(settled);
});

// While a running self-test holds the testing budget of the build card the host refuses a round ("already running"), so the version cards wait for its end like "Start improving".
test('"Try this version" waits while a self-test runs', async ({ page }) => {
  let testing = true;
  const id = 'c'.repeat(64);
  await rerunHost(page, { running: () => testing });
  await page.route(url => url.pathname.startsWith(`/api/workspaces/${wid}/improvement`), route => {
    const path = new URL(route.request().url()).pathname;
    if (path.endsWith('/alerts')) return route.fulfill({ json: [] });
    if (path.includes('/versions/')) return route.fulfill({ json: { candidate: { client_id: 'c', name: 'n', version: '2', spec_hash: 'a'.repeat(64) }, candidate_id: id,
      changes: [{ kind: 'instructions', reason: 'It never stated the shipping status.', text: 'State it.' }], card: null, approvable: false,
      why_not: 'This version has not been evaluated.', approved: false, rejected: false } });
    return route.fulfill({ json: { improve: { action: 'start_improvement', reason: 'The latest self-test ran on the current test set, so this agent can be improved now.' },
      new_set_version: { action: 'nothing', reason: 'x' }, weekly: { action: 'nothing', reason: 'x' }, weekly_scheduled: false, baseline_evaluation_id: 'e1',
      candidates: [{ task: 'task1', candidate_id: id }] } });
  });
  await page.goto(`/workspaces/${wid}/agent/quality`);
  const version = page.getByRole('region', { name: 'Version A', exact: true });
  await expect(page.getByRole('region', { name: 'Improve your agent', exact: true }).getByRole('status').first()).toHaveText('A self-test is already running.');
  await expect(version.getByRole('button', { name: 'Try this version' })).toBeDisabled();
  await expect(version.getByRole('button', { name: 'Do not use this version' })).toBeEnabled();   // a decision changes nothing that runs
  testing = false;
  await expect(version.getByRole('button', { name: 'Try this version' })).toBeEnabled({ timeout: 20_000 });
});
