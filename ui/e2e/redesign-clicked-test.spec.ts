/** A self-test of an agent whose Go live was clicked once (it is live, or its owner stopped it) is followed like any other: `GET …/next` is the
 * page's one poll, and it had no pace for such an agent, so both open tabs said "being tested" until they were loaded again. */
import { expect, test, type Page } from '@playwright/test';
import { nextInterval, paceOf } from '../src/components/nextPace';
import type { AgentNext } from '../src/api/generated';
import { clickedBefore, journeyHost, type JourneyState, testReport, WS } from './journey-fixtures';

const strip = (page: Page) => page.getByRole('region', { name: 'Where things stand' });
const record = { role: 'assistant', parts: [{ kind: 'record', id: 'record:eval:ev-2', record: 'self_test', at: '2026-12-25T09:05:00+00:00', version: null, count: 19, of: 20, graded: 20, untested: 0 }] };

for (const now of ['stopped', 'live'] as const) test(`a self-test of an agent that went live once is followed to its end in both tabs (${now})`, async ({ context }) => {
  test.setTimeout(120_000);
  let quality = testReport('e1', 18), testing = false;
  const tabs = await Promise.all((['design', 'quality'] as const).map(async tab => {
    const page = await context.newPage();
    const state = await journeyHost(page, 'built');
    const next: number[] = [], loads: string[] = [];
    page.on('request', request => { if (request.url().endsWith('/next')) next.push(Date.now()); });
    page.on('load', () => { loads.push(page.url()); });
    await page.route(url => url.pathname === `/api/workspaces/${WS}/quality`, route => route.fulfill({ json: quality }));
    await page.route(url => url.pathname === `/api/workspaces/${WS}/improvement`, route => route.fulfill({ json: { improve: testing
      ? { action: 'nothing', reason: 'A self-test is already running.' } : { action: 'start_improvement', reason: 'The latest self-test ran on the current test set, so this agent can be improved now.' },
    new_set_version: { action: 'nothing', reason: 'x' }, weekly: { action: 'nothing', reason: 'x' }, weekly_scheduled: false, baseline_evaluation_id: 'e1', candidates: [] } }));
    return { tab, page, state, next, loads };
  }));
  const host = (change: (state: JourneyState) => void) => { for (const { state } of tabs) change(state); };
  host(state => { state.review = { ...state.review, approval: { approved: true, rejected: false, event_id: 'ev' }, can_approve: false }; clickedBefore(state, now); });
  const ran = { state: 'passed', passed: 19, of: 20 }, gates = tabs[0].state.review.gates as Record<string, unknown>;
  const count = (done: number) => host(state => { state.review = { ...state.review, gates: null, test: { state: 'running', passed: null, of: null }, self_test: { done, total: 20, evaluation_id: 'ev-2' } }; });
  const [talk, tests] = [tabs[0].page, tabs[1].page];
  await tests.route('**/api/workspaces/*/quality/evaluations', route => { testing = true; count(3); return route.fulfill({ status: 202, json: { evaluation_id: 'ev-2' } }); });
  for (const { page, tab } of tabs) await page.goto(`/workspaces/${WS}/agent/${tab}`);
  const start = tests.getByRole('region', { name: 'Improve your agent' }).getByRole('button', { name: 'Start improving' });
  await expect(start).toBeEnabled({ timeout: 20_000 });
  await expect(talk.getByText('I will look at your site and your return policy.')).toBeVisible({ timeout: 20_000 });
  await tests.waitForTimeout(3000);   // both pages have read what they open with

  await tests.getByRole('button', { name: 'Run the self-test again', exact: true }).click();
  await expect(start).toBeDisabled();
  await expect(talk.locator('.selftest-progress')).toContainText('3 of 20', { timeout: 10_000 });
  count(11);   // it counts on, and only `/next` can say so
  await expect(talk.locator('.selftest-progress')).toContainText('11 of 20', { timeout: 10_000 });
  // the header of a live agent says that it is live, not what is tested beside it
  if (now === 'stopped') for (const { page } of tabs) await expect(strip(page)).toContainText('testing 11 of 20', { timeout: 10_000 });
  for (const { next } of tabs) next.length = 0;
  await tests.waitForTimeout(10_000);
  for (const { tab, next } of tabs) {
    expect(next.length, tab).toBeGreaterThanOrEqual(3);
    expect(next.length, tab).toBeLessThanOrEqual(5);
  }

  testing = false; quality = testReport('ev-2', 19);
  host(state => {
    state.review = { ...state.review, self_test: null, test: ran, gates: { ...gates, evaluation_id: 'ev-2', passed: 19 } };
    const said = state.transcript as { messages: unknown[] };
    state.transcript = { ...said, messages: [...said.messages, record] };
  });
  if (now === 'stopped') for (const { page } of tabs) await expect(strip(page)).toContainText('19 of 20 tests passed', { timeout: 10_000 });
  await expect(talk.locator('.studio-record')).toHaveCount(1, { timeout: 10_000 });
  await expect(talk.locator('.selftest-progress')).toHaveCount(0);
  await expect(tests.getByRole('region', { name: 'Latest report card' })).toContainText('19', { timeout: 10_000 });
  await expect(start).toBeEnabled({ timeout: 10_000 });

  // the platform starts the Brain's report some seconds after the end: the header says that the Brain works, on the Tests page too
  await tests.waitForTimeout(6000);
  host(state => { state.runId = 'run-report'; state.run = { ...state.run, status: 'running', output: null }; });
  await expect(strip(tests)).toContainText('Working', { timeout: 10_000 });
  host(state => { state.run = { ...state.run, status: 'completed', output: 'All done.' }; });
  await expect(strip(tests)).not.toContainText('Working', { timeout: 10_000 });
  for (const { loads } of tabs) expect(loads).toHaveLength(1);
});

type Built = NonNullable<AgentNext['built']>;
const next = (built: Partial<Built> | null, over: Partial<AgentNext> = {}): AgentNext => ({ workspace_id: WS, run: { run_id: 'r', status: 'completed' }, built, live: null, ...over });
const passed = { state: 'passed', passed: 18, of: 20 } as const, issues = { ...passed, state: 'issues' } as const;
const clicked = { clicked: true, can_go_live: false, approved: true };
/** Every state something can still happen in by itself has a pace; the rest has none. */
const STATES: [string, AgentNext | undefined, number | false][] = [
  ['nothing read yet', undefined, false],
  ['nothing built, the Brain at rest', next(null), false],
  ['the Brain works', next(null, { run: { run_id: 'r', status: 'running' } }), 3000],
  ['a build card waits for its answer', next(null, { run: { run_id: 'r', status: 'waiting_approval', approval: true, build_card: true } }), 3000],
  ['built, no test yet', next({ test: { state: 'none' }, can_go_live: true }), 3000],
  ['built, the promised test is due', next({ test: { state: 'none', due: true }, can_go_live: true }), 3000],
  ['built, a test runs', next({ test: { state: 'running' }, self_test: { done: 1, total: 20 }, can_go_live: true }), 3000],
  ['built, the answers are being checked', next({ test: { state: 'running' }, self_test: { done: 20, total: 20, checking: true }, can_go_live: true }), 3000],
  ['built, tested, Go live offered', next({ test: passed, can_go_live: true }), false],
  ['built, tested, Go live held back', next({ test: issues, can_go_live: false }), 15000],
  ['going live', next({ ...clicked, test: passed }, { live: { status: 'starting' } }), 3000],
  ['going live, waiting for its turn', next({ ...clicked, test: passed }, { live: { status: 'waiting' } }), 3000],
  ['stopping', next({ ...clicked, test: passed }, { live: { status: 'stopping' } }), 3000],
  ...(['live', 'stopped', 'failed'] as const).flatMap((status): [string, AgentNext, number | false][] => {
    const live = { live: { status } };
    return [[`${status}, nothing runs`, next({ ...clicked, test: passed }, live), false],
      [`${status}, never tested`, next({ ...clicked, test: { state: 'none' } }, live), false],
      [`${status}, a test is due`, next({ ...clicked, test: { state: 'none', due: true } }, live), 3000],
      [`${status}, a test was admitted and has no count yet`, next({ ...clicked, test: { state: 'running' }, self_test: null }, live), 3000],
      [`${status}, a test runs`, next({ ...clicked, test: { state: 'running' }, self_test: { done: 1, total: 20 } }, live), 3000],
      [`${status}, the answers are being checked`, next({ ...clicked, test: { state: 'running' }, self_test: { done: 20, total: 20, checking: true } }, live), 3000],
      [`${status}, the Brain tells the result or improves the agent`, next({ ...clicked, test: passed, improving: true }, { ...live, run: { run_id: 'r', status: 'running' } }), 3000]];
  }),
];
for (const [state, answer, pace] of STATES) test(`the pace of the one poll: ${state}`, () => { expect(nextInterval(answer)).toBe(pace); });

test('the pace of the one poll: it goes on for half a minute after a test, whose follow-up the platform starts by itself', () => {
  const read = {}, over = next({ ...clicked, test: passed }, { live: { status: 'stopped' } });
  expect(paceOf(read, over, 0)).toBe(false);
  expect(paceOf(read, next({ ...clicked, test: { state: 'running' } }, { live: { status: 'stopped' } }), 1000)).toBe(3000);
  expect(paceOf(read, over, 4000)).toBe(3000);
  expect(paceOf(read, over, 30_000)).toBe(3000);
  expect(paceOf(read, over, 31_000)).toBe(false);
  expect(paceOf({}, over, 4000)).toBe(false);   // another agent's read
});
