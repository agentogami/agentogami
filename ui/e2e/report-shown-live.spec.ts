import { mkdirSync } from 'node:fs';
import { expect, test, type BrowserContext, type Page } from '@playwright/test';
import { gates, review as builtReview, wid } from './agent-page-fixtures';
import { extraWorkspaceJson, isPageChoice, NO_SITE_MAP } from './api-fixtures';
import { nextOf } from './next-fixture';

// The Brain's report of a finished self-test, on the page the person has open: a turn the platform starts, never the person's own. The page's
// address names the turn the person started last (`brain_run`: a build, a message), and that name must not keep the newer turn off the screen.
const BUILT = 'Your agent is built. Its self-test is queued.';
const EVENT = 'The self-test finished. The Brain reports the result.';
const REPORT = '14 of 15 test questions passed. You can go live now, or I can fix the one that failed.';
const usage = { settled: { amount: 80, currency: 'USD' }, held: { amount: 0, currency: 'USD' } };
const totals = { passed: 14, failed: 1, indeterminate: 0, invalid: 0, incomplete: 0, of: 15 };
type Part = Record<string, unknown>;
type Turn = { id: string; status: 'running' | 'completed'; output: string | null; parts: { role: 'user' | 'assistant'; part: Part }[];
  /** a run the platform drove itself: no turn of the conversation once it has ended */ host?: boolean;
  /** the host's record lines that stand after this turn in the saved conversation */ after?: Part[] };

/** One host for every tab: what it answers follows the steps a real one goes through at the end of a self-test. The report turn takes two
 * model requests, and its first message is saved a moment after the turn was admitted, so a read can find the new turn with no words yet. */
class Host {
  turns: Turn[] = [{ id: 'run-build', status: 'completed', output: BUILT, parts: [
    { role: 'user', part: { kind: 'text', text: 'Build it.' } }, { role: 'assistant', part: { kind: 'text', text: BUILT } }] }];
  due = false; reviewDue = false;   // the self-test the build card promised is about to start, as the Tests read and as the review card says it
  notStarted: string | null = null;   // why the promised self-test did not start
  testing = false; evaluation: string | null = null; wake: 'report' | null = null;
  holds = false; admitting = false;   // a pressed test the host has accepted and not begun: the review card says it runs, with no count yet
  counts: Record<string, typeof totals> = {};   // the result of one evaluation, when it is not `totals`
  slowQuality = 0;                    // how long a read of the report takes
  header: unknown = null;             // what `/next` still answers, when it is behind the review card
  starts = 0; sent: string[] = []; reads: string[] = [];
  private ended: (() => void)[] = [];
  private gone: Turn[] = [];   // runs that are no turn of the conversation any more; their own result is still answered

  startTest(record = false) {
    this.testing = true; this.admitting = false; this.due = false; this.reviewDue = false; this.notStarted = null;
    if (record) this.records.push({ kind: 'record', id: 'record:started:j1', record: 'self_test_started', at: new Date().toISOString(), version: null, count: null });
  }
  records: Part[] = [];
  endTest(evaluation: string) {
    this.testing = false; this.evaluation = evaluation; this.wake = 'report';
    // the host's own line of a finished test, at the time it finished: before any turn about it
    (this.turns.at(-1)!.after ??= []).push({ kind: 'record', id: `record:eval:${evaluation}`, record: 'self_test', at: new Date().toISOString(), version: null, count: 14, of: 15, graded: 15, untested: 0 });
  }
  /** The scanner's pass: the turn is admitted, then the mark is cleared. Nothing of the turn is saved yet. */
  startReport(id = 'run-report') { this.turns.push({ id, status: 'running', output: null, parts: [] }); this.wake = null; }
  saveEvent(event = 'self_test_report') { this.turns.at(-1)!.parts.push({ role: 'user', part: { kind: 'event', event } }); }
  endReport(text = REPORT) {
    const turn = this.turns.at(-1)!;
    turn.parts.push({ role: 'assistant', part: { kind: 'text', text } });
    turn.status = 'completed'; turn.output = text;
    this.closeStreams();
  }
  slowTranscript = 0;   // how long a read of the conversation takes
  endHostRun(text: string) { const turn = this.turns.find(item => item.host)!; turn.status = 'completed'; turn.output = text; this.closeStreams(); }
  private newest() { return [...this.turns].reverse().find(turn => !turn.host || turn.status === 'running')!; }
  ends(run: Turn) { this.gone.push(run); this.closeStreams(); }
  private closeStreams() { for (const done of this.ended.splice(0)) done(); }
  readsOf(suffix: string) { return this.reads.filter(path => path.endsWith(suffix)).length; }
  result(id: string) {
    const turn = [...this.turns, ...this.gone].find(item => item.id === id);
    return turn && { run_id: id, status: turn.status, output: turn.output, partial: null, limit_reason: null, verification_status: 'not_requested',
      pending_approvals: [], unresolved_operations: [], usage, ...(turn.host && turn.status === 'completed' ? { host_started: true } : {}) };
  }
  private counted() { return this.counts[this.evaluation ?? ''] ?? totals; }
  /** As the host's: the newest report names its own evaluation, and there is none from the moment a newer test is accepted. */
  review() {
    const { passed, of, failed } = this.counted(), runs = this.testing || this.admitting;
    return builtReview({ gates: this.evaluation && !this.reviewDue && !runs ? gates({ evaluation_id: this.evaluation, passed, of, failed }) : null,
      ...(this.reviewDue ? { test: { state: 'none', passed: null, of: null, due: true } } : runs ? { test: { state: 'running', passed: null, of: null } }
        : this.evaluation ? { test: { state: passed === of ? 'passed' : 'issues', passed, of, failed } } : {}),
      self_test: this.testing ? { done: this.done, total: 15, checking: this.checking } : null });
  }
  checking = false;
  done = 3;

  answer(path: string) {
    if (path.endsWith('/quality')) return { report: this.evaluation && { evaluation_id: this.evaluation, phase: 'completed',
      current: { version: 'v1', totals: this.counted(), cost: { settled: 0.1, held: 0, currency: 'USD' }, active_time_s: 5, completed_at: new Date().toISOString() },
      baseline: null, net_passes: null, totals: this.counted(), by_source: {}, by_tile: {}, failures: [], failures_hidden: 0, regressions: [], fixed: [], untested_tiles: [],
      incomplete: false, incomplete_reason: null, gates: { complete: true, safety: true, easy: true, overall: true, regressions: true, overall_percent: 90,
        accepted_exceptions: [], eligible: true }, judge: { model: 'judge', calibrated: false, label: 'uncalibrated' }, accepted_risks: [], requires_version_approval: false },
      coverage: { untested_tiles: [], untested_evidence_settings: null }, self_test_due: this.due,
      self_test: this.notStarted && { evaluation_id: null, state: 'not_started', reason: this.notStarted, retrying: false } };
    if (path.endsWith('/designer/review')) return this.review();
    if (path.endsWith('/designer/autopilot')) return { bound: false, open: false, used: 0, allowed: 0, reason: null, wake: this.wake };
    if (path.endsWith(`/${wid}/next`)) return nextOf(wid, { review: this.header ?? this.review(), version: 1, run: this.result(this.turns.at(-1)!.id) });
    if (path.endsWith('/brain/transcript')) return { session_id: `brain:${wid}`, latest_run_id: this.newest().id,
      messages: [...this.turns.flatMap(turn => [...turn.parts.map(({ role, part }, index) => ({ role, parts: [{ ...part, id: `${turn.id}:${index}:0` }] })),
        ...(turn.after ?? []).map(part => ({ role: 'assistant', parts: [part] }))]),
        ...this.records.map(part => ({ role: 'assistant', parts: [part] }))] };
    if (path.includes('/brain/runs/')) return this.result(path.split('/').at(-1)!);
    if (path.endsWith('/mode')) return { session_id: `brain:${wid}`, selected_mode: 'work', updated_at: null };
    if (path.endsWith('/composition')) return { report: { ok: false, refusals: [], composition: null, validation: null } };
    return extraWorkspaceJson(path, wid) ?? { workspace_id: wid, client_agent_id: 'saved-agent' };
  }

  async serve(target: Page | BrowserContext) {
    await target.route('**/v1/**', route => route.fulfill({ json: { pending: [], agents: [], workspaces: [], choices: [], messages: [] } }));
    await target.route('**/api/inbox', route => route.fulfill({ json: { count: 0, approvals: [], questions: [] } }));
    await target.route('**/api/workspaces/**', async route => {
      const path = new URL(route.request().url()).pathname;
      this.reads.push(path);
      if (this.slowQuality && path.endsWith('/quality')) {   // answered as it was when it was asked for
        const answer = this.answer(path);
        await new Promise(resolve => setTimeout(resolve, this.slowQuality));
        return route.fulfill({ json: answer });
      }
      if (this.slowTranscript && path.endsWith('/brain/transcript')) await new Promise(resolve => setTimeout(resolve, this.slowTranscript));
      if (isPageChoice(path)) return route.fulfill(NO_SITE_MAP);
      if (path.endsWith('/files/design/proposed-spec.json')) return route.fulfill({ status: 404, json: { error: 'No proposal' } });
      if (path.endsWith('/quality/evaluations')) { this.starts++; if (this.holds) this.admitting = true; else this.startTest(); return route.fulfill({ status: 202, json: { evaluation_id: 'eval-again' } }); }
      return route.fulfill({ json: this.answer(path) });
    });
    // The turn's own stream: open while it works, and its end arrives on it.
    await target.route('**/api/runs/*/events?*', async route => {
      const id = new URL(route.request().url()).pathname.split('/').at(-2)!;
      if (this.result(id)?.status === 'running') await new Promise<void>(resolve => this.ended.push(resolve));
      const event = { schema_version: 1, event_id: 'e1', seq: 1, ts: new Date().toISOString(), type: 'run.completed', run_id: id, payload: {} };
      await route.fulfill({ contentType: 'text/event-stream', body: `id: 1\nevent: run.completed\ndata: ${JSON.stringify(event)}\n\n` }).catch(() => {});
    });
    await target.route('**/api/sessions/*/runs', route => {
      const input = route.request().postDataJSON().input as string, id = `run-said-${this.sent.length}`;
      this.sent.push(input);
      this.turns.push({ id, status: 'completed', output: 'Noted.', parts: [{ role: 'user', part: { kind: 'text', text: input } }, { role: 'assistant', part: { kind: 'text', text: 'Noted.' } }] });
      return route.fulfill({ status: 202, json: { run_id: id } });
    });
  }

  /** The end of a test as the walk saw it: the report turn is admitted, a page that reads finds it still working, then it ends. */
  async report(evaluation = 'eval-1', run = 'run-report', text = REPORT) {
    this.reads = [];
    this.endTest(evaluation);
    await expect.poll(() => this.readsOf('/quality'), { message: 'the page reads the report of the test', timeout: 15_000 }).toBeGreaterThan(0);
    await expect.poll(() => this.readsOf('/designer/autopilot'), { message: 'the page asks whether a turn is due', timeout: 15_000 }).toBeGreaterThan(0);
    this.startReport(run);
    const seen = this.readsOf('/brain/transcript');
    await expect.poll(() => this.readsOf('/brain/transcript'), { message: 'the page reads the conversation while the report is written', timeout: 15_000 }).toBeGreaterThan(seen);
    this.saveEvent();
    await expect.poll(() => this.readsOf(`/brain/runs/${run}`), { message: 'the page follows the report turn', timeout: 15_000 }).toBeGreaterThan(0);
    this.endReport(text);
  }
}

const TALK = `/workspaces/${wid}/agent/design?brain_run=run-build`;   // where a build started or approved by the person leaves the page
async function open(page: Page, address = TALK) {
  await page.goto(address);
  await expect(page.getByText(BUILT, { exact: true })).toBeVisible();
}
const running = (page: Page) => expect(page.getByText('Testing your agent: 3 of 15 cases', { exact: true })).toBeVisible({ timeout: 20_000 });
/** Exactly one report, as the Brain's ordinary message under its event line, and nothing of an earlier turn or of the platform's own ids. */
async function shownOnce(page: Page, text = REPORT) {
  await expect(page.getByText(text, { exact: true })).toBeVisible({ timeout: 15_000 });
  await expect(page.getByText(text, { exact: true })).toHaveCount(1);
  await expect(page.getByLabel('Your message').filter({ hasText: 'self-test' })).toHaveCount(0);
  await expect(page.getByText(/\(evaluation [0-9a-z-]+\)/)).toHaveCount(0);
}
async function shot(page: Page, name: string) {
  if (!process.env.KSHOTS_DIR) return;
  mkdirSync(process.env.KSHOTS_DIR, { recursive: true });
  await page.screenshot({ path: `${process.env.KSHOTS_DIR}/${name}.png` });
}

test('the test the build started: the report appears on the open page by itself, once, also after a reload', async ({ page }) => {
  const host = new Host(); await host.serve(page);
  host.startTest();
  await open(page); await running(page);
  await host.report();
  await shownOnce(page);
  await expect(page.getByText(EVENT, { exact: true })).toHaveCount(1);
  await shot(page, 'report-on-the-open-page');
  await page.reload();
  await shownOnce(page);
  await expect.poll(() => host.readsOf('/brain/runs/run-report'), 'the newest turn is the one on screen after a reload too').toBeGreaterThan(1);
  expect(host.sent, 'nothing was sent for the person').toEqual([]);
});

test('the test the build card promised: the platform starts it, and the open page follows it and shows the report', async ({ page }) => {
  const host = new Host(); await host.serve(page);
  host.due = true;
  await open(page);
  await expect(page.getByText('Testing your agent: 3 of 15 cases', { exact: true })).toHaveCount(0);
  host.startTest();
  await running(page);
  await shot(page, 'promised-test-running');
  await host.report();
  await shownOnce(page);
});

// The run that starts the promised test is the platform's own. While it works it is the newest run, so the open page follows it, and when it
// ended its book-keeping text ("Started the self-test ... (evaluation b7d8...)") stood in the chat until the conversation was read again.
test('the platform\'s own run that starts the test never shows its text in the conversation', async ({ page }) => {
  const host = new Host(); await host.serve(page);
  const raw = 'Started the self-test the build card promised (evaluation b7d88a6a).';
  await page.addInitScript(text => {   // seen even if it stands there for one frame
    const seen = window as unknown as { rawSeen?: boolean };
    new MutationObserver(() => { if (document.body?.innerText.includes(text)) seen.rawSeen = true; }).observe(document, { childList: true, subtree: true, characterData: true });
  }, raw);
  host.due = true; host.reviewDue = true;
  await open(page);
  host.turns.push({ id: 'run-host', status: 'running', output: null, parts: [], host: true });
  await expect.poll(() => host.readsOf('/brain/runs/run-host'), { timeout: 20_000 }).toBeGreaterThan(0);
  host.endHostRun(raw);
  host.startTest(true);
  await expect(page.getByText('The self-test has started. It is part of the build you approved.', { exact: true })).toBeVisible({ timeout: 20_000 });
  await running(page);
  expect(await page.evaluate(() => (window as unknown as { rawSeen?: boolean }).rawSeen ?? false)).toBe(false);
});

// While the Brain's report of a finished test is due the page reads the conversation every few seconds; the notice left with each read.
test('the notice of a finished self-test stays while the page reads the conversation again', async ({ page }) => {
  const host = new Host(); await host.serve(page);
  host.slowTranscript = 700;
  await open(page);
  host.startTest();
  await page.evaluate(() => window.dispatchEvent(new Event('focus')));
  await page.reload();
  await running(page);
  host.endTest('eval-1');
  const notice = page.locator('.selftest-notice');
  await expect(notice).toBeVisible({ timeout: 20_000 });
  await page.evaluate(() => {
    const seen = window as unknown as { gone: number }; seen.gone = 0;
    new MutationObserver(() => { if (!document.querySelector('.selftest-notice')) seen.gone++; }).observe(document.body, { childList: true, subtree: true });
  });
  const reads = host.readsOf('/brain/transcript');
  await expect.poll(() => host.readsOf('/brain/transcript'), { timeout: 25_000 }).toBeGreaterThan(reads + 1);
  await page.waitForTimeout(900);
  expect(await page.evaluate(() => (window as unknown as { gone: number }).gone)).toBe(0);
  // a press while such a read is on its way still sends the person's one message
  await expect.poll(() => host.readsOf('/brain/transcript'), { timeout: 15_000 }).toBeGreaterThan(reads + 2);
  await notice.getByRole('button', { name: 'Continue with Brain', exact: true }).click();
  await expect.poll(() => host.sent.length, { timeout: 15_000 }).toBe(1);
  await expect(notice).toHaveCount(0);
});

// A rebuilt agent: the page read its Tests page before the build, and that read still says nothing is due. The review card, which the page reads
// again after a build, says the test is due: the line of its start came only when the test was over.
for (const [lang, line, checking] of [['en', 'The self-test has started. It is part of the build you approved.', 'Testing your agent: every question was asked. The answers are being checked now.'],
  ['fa', 'خودآزمایی آغاز شد. این بخشی از ساختی است که تأیید کردید.', 'در حال آزمایش دستیار شما: همهٔ پرسش‌ها پرسیده شدند. اکنون پاسخ‌ها بررسی می‌شوند.']] as const) {
  test(`a rebuilt agent: the open page says the self-test has started while it runs (${lang})`, async ({ page }) => {
    await page.addInitScript(value => localStorage.setItem('agentogami_studio_language', value), lang);
    const host = new Host(); await host.serve(page);
    host.evaluation = 'eval-before';                                     // the test of the version before
    await open(page);
    await expect.poll(() => host.readsOf('/quality')).toBeGreaterThan(0);
    await expect(page.locator('.selftest-notice')).toBeVisible();
    host.reviewDue = true; host.due = true;                              // the build the person approved is made
    await page.evaluate(() => window.dispatchEvent(new Event('agentogami:credential-changed')));   // a change on the page: the review card is read again
    await expect(page.getByRole('region', { name: 'Where things stand' })).toContainText(lang === 'en' ? 'the self-test is starting' : 'خودآزمایی در حال آغاز است', { timeout: 15_000 });
    await expect(page.locator('.selftest-notice'), 'the result of the test before is not said beside a test that starts').toHaveCount(0);
    await shot(page, `test-starting-${lang}`);
    host.startTest(true);
    await expect(page.getByText(line, { exact: true })).toBeVisible({ timeout: 15_000 });
    expect(host.testing, 'the test still runs').toBe(true);
    await shot(page, `test-started-line-${lang}`);
    host.done = 15;                                                      // every question is answered: no "15 of 15" that stands still
    await expect(page.getByText(checking, { exact: true })).toBeVisible({ timeout: 15_000 });
    await expect(page.getByText(/15 of 15|۱۵ از ۱۵/)).toHaveCount(0);
    await shot(page, `answers-checked-${lang}`);
  });
}

test('a promised test that could not start: the open page shows why, and the turn of the Brain about it', async ({ page }) => {
  const host = new Host(); await host.serve(page);
  host.due = true;
  await open(page);
  host.notStarted = 'there are no approved test questions for this agent yet';
  const told = 'I could not test it yet: there are no test questions. Shall I write five from your price list?';
  host.startReport('run-untested'); host.saveEvent('untested_build');
  await expect.poll(() => host.readsOf('/brain/runs/run-untested'), { timeout: 20_000 }).toBeGreaterThan(0);
  host.due = false; host.endReport(told);
  await expect(page.getByText('The self-test could not start. The Brain looks into it.', { exact: true })).toBeVisible({ timeout: 15_000 });
  await expect(page.getByText(told, { exact: true })).toHaveCount(1);
  await expect(page.getByLabel('Your message').filter({ hasText: 'self-test' })).toHaveCount(0);
  await shot(page, 'promised-test-not-started');
  expect(host.sent, 'nothing was sent for the person').toEqual([]);
});

test('a page that was reloaded while the test ran shows the report by itself', async ({ page }) => {
  const host = new Host(); await host.serve(page);
  host.startTest();
  await open(page); await running(page);
  await page.reload(); await running(page);
  await host.report();
  await shownOnce(page);
});

test('two tabs open: each shows the report by itself, once', async ({ context }) => {
  const host = new Host(); await host.serve(context);
  const first = await context.newPage(), second = await context.newPage();
  host.startTest();
  await open(first); await open(second, `/workspaces/${wid}/agent/design`);
  await running(first); await running(second);
  await host.report();
  await shownOnce(first); await shownOnce(second);
});

test('a person on "Try it" when the test ends sees the report in the conversation beside it', async ({ page }) => {
  const host = new Host(); await host.serve(page);
  host.startTest();
  await open(page); await running(page);
  await page.getByRole('tab', { name: 'Live preview' }).click();
  await host.report();
  await shownOnce(page);
});

test('a person on another tab of the agent page finds the report in Talk when they come back', async ({ page }) => {
  const host = new Host(); await host.serve(page);
  host.startTest();
  await open(page); await running(page);
  await page.getByRole('link', { name: 'Settings', exact: true }).click();
  await expect(page).toHaveURL(/agent\/settings/);
  await host.report();
  await page.getByRole('link', { name: 'Talk to Brain', exact: true }).first().click();
  await shownOnce(page);
});

test('"Run the self-test again" on a page nobody wrote in: the second report appears too, and each once', async ({ page }) => {
  const host = new Host(); await host.serve(page);
  host.startTest();
  await open(page); await running(page);
  await host.report();
  await shownOnce(page);
  await page.getByRole('button', { name: 'Run the self-test again', exact: true }).click();
  await expect.poll(() => host.starts).toBe(1);
  await running(page);
  await host.report('eval-again', 'run-report-2', 'All 15 test questions passed. I would go live now.');
  await shownOnce(page, 'All 15 test questions passed. I would go live now.');
  await shownOnce(page);
  await expect(page.getByText(EVENT, { exact: true })).toHaveCount(2);
});

test('the platform\'s own start of a self-test, seen while it works, leaves the screen when it ends: its text is nobody\'s answer', async ({ page }) => {
  const host = new Host(); await host.serve(page);
  // the host counts this run as the newest one only while it works (tests/hosts/test_quality_evaluation_route.py)
  host.turns.push({ id: 'run-start', status: 'running', output: null, parts: [] });
  await open(page);
  await expect.poll(() => host.readsOf('/brain/runs/run-start'), { timeout: 15_000 }).toBeGreaterThan(0);
  await expect(page.getByRole('button', { name: 'Stop', exact: true })).toBeVisible();
  const start = host.turns.pop()!;
  start.status = 'completed'; start.output = 'Started the self-test of the current build (evaluation 0a1b2c3d).';
  host.ends(start);
  await expect.poll(() => host.readsOf('/brain/runs/run-start')).toBeGreaterThan(1);
  await expect(page.getByRole('button', { name: 'Stop', exact: true })).toHaveCount(0);
  await expect(page.getByText(/\(evaluation /)).toHaveCount(0);
  await expect(page.getByText(BUILT, { exact: true })).toHaveCount(1);
});

test('the person goes on after the report, and Back still opens the earlier turn', async ({ page }) => {
  const host = new Host(); await host.serve(page);
  await open(page);
  await page.getByRole('textbox', { name: 'Message Brain' }).fill('Thank you.');
  await page.getByRole('button', { name: 'Send', exact: true }).click();
  await expect(page).toHaveURL(/brain_run=run-said-0/);
  await expect(page.getByText('Noted.', { exact: true })).toBeVisible();
  host.startTest();
  await page.reload(); await running(page);
  await host.report();
  await shownOnce(page);
  await page.getByRole('textbox', { name: 'Message Brain' }).fill('Fix it.');
  await page.getByRole('button', { name: 'Send', exact: true }).click();
  await expect(page).toHaveURL(/brain_run=run-said-1/);
  await expect(page.getByText('Noted.', { exact: true })).toHaveCount(2);
  host.reads = [];
  await page.goBack();
  await expect(page).toHaveURL(/brain_run=run-said-0/);
  await expect.poll(() => host.readsOf('/brain/runs/run-said-0') + host.readsOf('/brain/runs/run-report')).toBeGreaterThan(0);
  await page.waitForTimeout(3000);   // also once the earlier turn and the conversation are read
  expect(host.readsOf('/brain/runs/run-said-1'), 'the newest turn does not take the page back').toBe(0);
  expect(host.sent).toEqual(['Thank you.', 'Fix it.']);
});

test('while a self-test runs, one change on the page asks where the agent stands once, not once per part of the page', async ({ page }) => {
  const host = new Host(); await host.serve(page);
  host.startTest();
  await open(page); await running(page);
  await page.waitForTimeout(1000);   // what the page opens with is in
  let asked = 0, cancelled = 0;
  page.on('request', request => { if (request.url().endsWith('/next')) asked++; });
  page.on('requestfailed', request => { if (request.url().endsWith('/next')) cancelled++; });
  // the count goes on: `/next` is the one read that follows it, and nothing beside it is asked for the count
  const from = host.readsOf('/designer/review');
  await expect.poll(() => asked, { timeout: 25_000 }).toBeGreaterThanOrEqual(3);
  expect(host.readsOf('/designer/review')).toBe(from);
  expect(cancelled, 'reads cancelled by the page itself').toBeLessThan(4);   // five parts asked at each change: four of them were cancelled each time
});

/** Every time a piece of the page appears, also for one frame. */
async function countAppearances(page: Page, name: string, selector: string, text: string) {
  await page.evaluate(([key, where, words]) => {
    const seen = window as unknown as Record<string, number>; seen[key] = 0;
    new MutationObserver(() => { if ([...document.querySelectorAll(where)].some(node => node.textContent?.includes(words))) seen[key]++; })
      .observe(document.body, { childList: true, subtree: true, characterData: true });
  }, [name, selector, text] as const);
}
const appearances = (page: Page, name: string) => page.evaluate(key => (window as unknown as Record<string, number>)[key], name);
const strip = (page: Page) => page.getByRole('region', { name: 'Where things stand' });
const again = (page: Page) => page.getByRole('button', { name: 'Run the self-test again', exact: true });
const TESTS = `/workspaces/${wid}/agent/quality`;

// An owner pressed the button, and it was offered again seconds later until the page had seen the test start; the Tests page in another tab
// offered it all along; and at the end it came back while the header still said the test ran.
for (const [where, address, other] of [['conversation page', TALK, TESTS], ['Tests page', TESTS, TALK]] as const) {
  test(`"Run the self-test again" stays away from the press to the end of the test, on both open pages (${where})`, async ({ page, context }) => {
    test.setTimeout(90_000);
    const host = new Host(); await host.serve(context);
    host.counts['eval-1'] = { ...totals, passed: 12, failed: 1, indeterminate: 2 };   // the notice offers the button as well, beside no report card
    host.evaluation = 'eval-1'; host.holds = true;
    const second = await context.newPage();
    await page.goto(address); await second.goto(other);
    for (const tab of [page, second]) await expect(again(tab)).toBeVisible();
    await again(page).click();
    for (const tab of [page, second]) {
      await expect(again(tab)).toHaveCount(0, { timeout: 2_000 });
      await countAppearances(tab, 'offered', 'button', 'Run the self-test again');
    }
    await expect.poll(() => host.starts).toBe(1);
    await page.waitForTimeout(12_000);   // accepted, not begun
    host.startTest();
    for (const tab of [page, second]) await expect(strip(tab)).toContainText('testing 3 of 15', { timeout: 20_000 });
    host.header = host.review();         // the header's read is behind the review card's when the test ends
    host.endTest('eval-again');
    await page.waitForTimeout(7_000);
    for (const tab of [page, second]) {
      await expect(strip(tab)).toContainText('testing 3 of 15');
      expect(await appearances(tab, 'offered')).toBe(0);
    }
    host.header = null;
    for (const tab of [page, second]) await expect(again(tab)).toBeVisible({ timeout: 20_000 });
    expect(host.starts, 'one press, one test').toBe(1);
  });
}

// A notice belongs to one test: the result of the test before stood 24 seconds into the new one, and came back for a moment at its end.
test('the notice of a finished test is gone when a newer one starts, and never says the result of the one before', async ({ page }) => {
  const host = new Host(); await host.serve(page);
  host.counts['eval-1'] = { ...totals, passed: 15, failed: 0 };
  host.evaluation = 'eval-1'; host.holds = true;
  await open(page);
  const notice = page.locator('.selftest-notice');
  await expect(notice).toContainText('15 of 15 passed');
  await again(page).click();
  await expect.poll(() => host.starts).toBe(1);
  await expect(notice).toHaveCount(0, { timeout: 2_000 });
  await countAppearances(page, 'old', '.selftest-notice', '15 of 15');
  host.startTest();
  await running(page);
  host.slowQuality = 1500;
  host.endTest('eval-2');
  await expect(notice).toContainText('14 of 15 passed', { timeout: 20_000 });
  expect(await appearances(page, 'old')).toBe(0);
});

// The card in the conversation and the header counted from two reads, and the last minute of a test stood at one number with no word why.
test('the conversation and the header say the same count, and the last part of the test has its name', async ({ page }) => {
  const host = new Host(); await host.serve(page);
  host.startTest();
  await open(page); await running(page);
  host.header = host.review();
  host.done = 9;
  const reads = host.readsOf('/next');
  await expect.poll(() => host.readsOf('/next'), { timeout: 20_000 }).toBeGreaterThan(reads + 1);
  await expect(strip(page)).toContainText('testing 3 of 15');
  await expect(page.getByText('Testing your agent: 3 of 15 cases', { exact: true })).toBeVisible();
  host.header = null;
  await expect(page.getByText('Testing your agent: 9 of 15 cases', { exact: true })).toBeVisible({ timeout: 15_000 });
  await expect(strip(page)).toContainText('testing 9 of 15');
  host.checking = true;   // every question was asked, six answers wait for the checker
  await expect(page.getByText('Testing your agent: every question was asked. Checking the answers: 9 of 15 checked.', { exact: true })).toBeVisible({ timeout: 15_000 });
  await expect(strip(page)).toContainText('checking the answers: 9 of 15 checked');
});

// The notice went away by itself some seconds after the test, when the Brain began to write its report of it. It stays until that report is
// said; from then on it has nothing left to offer.
for (const lang of ['en', 'fa'] as const) {
  test(`the notice stays while the Brain writes its report, and goes once the report is said (${lang})`, async ({ page }) => {
    await page.addInitScript(value => localStorage.setItem('agentogami_studio_language', value), lang);
    const host = new Host(); await host.serve(page);
    host.startTest();
    await page.goto(TALK);
    await expect(page.locator('.selftest-progress')).toBeVisible({ timeout: 20_000 });
    host.endTest('eval-1');
    const notice = page.locator('.selftest-notice'), result = notice.locator('p').first();
    await expect(notice).toBeVisible({ timeout: 20_000 });
    const said = (await result.textContent())!;
    const next = notice.getByRole('button', { name: lang === 'en' ? 'Continue with Brain' : 'ادامه با مغز', exact: true });
    await expect(next).toBeEnabled();
    host.startReport();
    await expect.poll(() => host.readsOf('/brain/runs/run-report'), { timeout: 20_000 }).toBeGreaterThan(0);
    await expect(next).toBeDisabled();   // the Brain is writing: nothing can be handed to it now
    await expect(result).toHaveText(said);
    host.saveEvent();
    await page.waitForTimeout(1000);
    await expect(result).toHaveText(said);
    await notice.scrollIntoViewIfNeeded();
    await shot(page, `notice-while-the-brain-writes-${lang}`);
    host.endReport();
    await expect(page.getByText(REPORT, { exact: true })).toBeVisible({ timeout: 15_000 });
    await expect(notice).toHaveCount(0);
    await page.reload();
    await expect(page.getByText(REPORT, { exact: true })).toBeVisible();
    await page.waitForTimeout(800);
    await expect(notice).toHaveCount(0);
    expect(host.sent, 'nothing was sent for the person').toEqual([]);
  });
}

test('until the report is said the notice hands over with one press, or is closed, and the person\'s own message ends it', async ({ page }) => {
  const host = new Host(); await host.serve(page);
  host.startTest();
  await open(page); await running(page);
  host.endTest('eval-1');
  const notice = page.locator('.selftest-notice');
  await notice.getByRole('button', { name: 'Continue with Brain', exact: true }).click({ timeout: 20_000 });
  await expect.poll(() => host.sent).toEqual(['The self-test has finished. Please continue.']);
  await expect(notice).toHaveCount(0);
  // another test; this time the person writes their own words
  host.startTest(); await page.reload(); await running(page);
  host.endTest('eval-2');
  await expect(notice).toBeVisible({ timeout: 20_000 });
  await page.getByLabel('Message Brain').fill('Thanks, what does it cost?');
  await page.getByRole('button', { name: 'Send', exact: true }).click();
  await expect.poll(() => host.sent.length).toBe(2);
  await expect(notice).toHaveCount(0);
  // and a third, closed: nothing is sent, and it stays closed
  host.startTest(); await page.reload(); await running(page);
  host.endTest('eval-3');
  await notice.getByRole('button', { name: 'Dismiss', exact: true }).click({ timeout: 20_000 });
  await expect(notice).toHaveCount(0);
  await page.reload();
  await page.waitForTimeout(800);
  await expect(notice).toHaveCount(0);
  expect(host.sent.length).toBe(2);
});
