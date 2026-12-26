import { expect, test } from '@playwright/test';
import type { Page } from '@playwright/test';

const world = (over: Record<string, unknown> = {}) => ({ provenance: 'synthetic:agentogami-demo-v1', made_up: true, built: true, tables: [{
  name: 'orders', columns: ['id', 'status', 'total'], rows: [{ id: 1, status: 'pending', total: 25 }, { id: 2, status: 'pending', total: 50 }] }], ...over });
// The sample world is offered to an agent that asked for a connection (its Connections tile is "needs you").
const blueprint = (connections = 'needs_you') => ({ source_hash: null, spec_hash: null, build_identity: null, changed_since_build: false,
  steps: [], ready_count: 0, missing: [], attention_count: 0, fingerprint: `bp-${connections}`,
  tiles: ['purpose', 'knowledge', 'connections', 'actions', 'guardrails', 'model'].map(key => ({ key, summary: key, explanation: '', origin: 'fixture',
    state: key === 'connections' ? connections : 'not_started' })) });
const asked = (page: Page) => page.evaluate(() => (window as unknown as { asked?: string[] }).asked ?? []);

test('T05.25 Try on sample data shows the made-up shop and hands the designer a fixed request', async ({ page }) => {
  await page.route('**/api/workspaces/ws1/events**', route => route.abort());
  await page.route('**/api/workspaces/ws1/blueprint', route => route.fulfill({ json: blueprint() }));
  await page.route('**/api/workspaces/ws1/sample-world', route => route.fulfill({ json: world() }));
  await page.goto('/e2e/designer-cards.html?card=sample');
  await expect(page.getByRole('table', { name: 'Sample orders' })).toBeVisible();
  await expect(page.getByText('Made up', { exact: true })).toBeVisible();
  await expect(page.getByText('no real customer, key or system is used', { exact: false })).toBeVisible();
  expect(await asked(page)).toEqual([]);                       // showing the world starts nothing
  await page.getByRole('button', { name: 'Try on sample data' }).click();
  const [request] = await asked(page);
  expect(request).toContain('made-up sample data');
});

test('T05.25 an agent that is not built cannot be tried yet, and a host without the world shows nothing', async ({ page }) => {
  await page.route('**/api/workspaces/ws1/events**', route => route.abort());
  await page.route('**/api/workspaces/ws1/blueprint', route => route.fulfill({ json: blueprint() }));
  await page.route('**/api/workspaces/ws1/sample-world', route => route.fulfill({ json: world({ built: false }) }));
  await page.goto('/e2e/designer-cards.html?card=sample');
  await expect(page.getByRole('button', { name: 'Try on sample data' })).toBeDisabled();
  await expect(page.getByText('Build your agent first, then you can try it here.')).toBeVisible();
  await page.unroute('**/api/workspaces/ws1/sample-world');
  await page.route('**/api/workspaces/ws1/sample-world', route => route.fulfill({ status: 404, json: { detail: 'no' } }));
  await page.reload();
  await expect(page.getByRole('region', { name: 'Try on sample data' })).toHaveCount(0);
  await expect(page.getByRole('button', { name: 'Try on sample data' })).toHaveCount(0);
});

const CAND = 'c'.repeat(64);
const review = (over: Record<string, unknown> = {}) => ({ candidate: { client_id: 'c', name: 'n', version: '2', spec_hash: 'a'.repeat(64) },
  candidate_id: CAND, changes: [{ kind: 'instructions', reason: 'It never stated the shipping status.', text: 'State it.' }],
  card: null, approvable: false, why_not: 'This version has not been evaluated.', approved: false, rejected: false, ...over });
const decision = (action: string, reason: string) => ({ action, reason });
const improvement = (over: Record<string, unknown> = {}) => ({ improve: decision('start_improvement', 'The latest self-test ran on the current test set, so this agent can be improved now.'),
  new_set_version: decision('nothing', 'x'), weekly: decision('nothing', 'x'), weekly_scheduled: false, baseline_evaluation_id: 'e1',
  candidates: [{ task: 'task1', candidate_id: CAND }], ...over });

test('T04.99 the Improve control, a version and the weekly alerts are the person\'s to act on', async ({ page }) => {
  let current = review();
  const posts: { path: string; body: unknown }[] = [];
  await page.route('**/api/workspaces/ws1/events**', route => route.abort());
  await page.route('**/api/workspaces/ws1/improvement**', route => {
    const request = route.request();
    const path = new URL(request.url()).pathname.replace('/api/workspaces/ws1/improvement', '');
    if (request.method() === 'POST') {
      posts.push({ path, body: request.postDataJSON() });
      if (path.endsWith('/round')) { current = review({ card: { totals: { passed: 5, of: 6 }, comparison: { net_passes: 2 } },
        approvable: true, why_not: null }); return route.fulfill({ json: { task: 'task1', candidate_id: CAND, run_id: 'r1' } }); }
      current = review({ ...current, rejected: request.postDataJSON().decision === 'reject', approved: request.postDataJSON().decision === 'confirm' });
      return route.fulfill({ json: current });
    }
    if (path === '') return route.fulfill({ json: improvement() });
    if (path === '/alerts') return route.fulfill({ json: [{ evaluation_id: 'w1', report_sha256: 'a'.repeat(64), findings: {},
      new_failures: [{ id: 'f'.repeat(64), name: 'Has it shipped?', result: 'failed', tile: 'orders' }] }] });
    return route.fulfill({ json: current });
  });
  await page.goto('/e2e/designer-cards.html?card=improve');
  await expect(page.getByText('The latest self-test ran on the current test set, so this agent can be improved now.')).toBeVisible();
  await page.getByRole('button', { name: 'Start improving' }).click();
  expect((await asked(page))[0]).toContain('improve my agent');
  await expect(page.getByRole('button', { name: 'Start improving' })).toBeDisabled();       // one click is one request
  await expect(page.getByText('Has it shipped?', { exact: false })).toBeVisible();
  const version = page.getByRole('region', { name: 'Version A' });
  await expect(version.getByText('Changes the instructions: It never stated the shipping status.')).toBeVisible();
  await expect(version.getByText('This version has not been evaluated.')).toBeVisible();
  await expect(version.getByRole('button', { name: 'Approve this version' })).toBeDisabled();  // the host says no
  await version.getByRole('button', { name: 'Try this version' }).click();
  await expect(version.getByText('5 of 6 test questions passed (2 more than now).')).toBeVisible();
  expect(posts[0]).toEqual({ path: '/task1/versions/' + CAND + '/round', body: { baseline: 'e1' } });
  await version.getByRole('button', { name: 'Approve this version' }).click();
  await expect(version.getByText('You approved it')).toBeVisible();
  expect(posts[1].body).toEqual({ decision: 'confirm', baseline: 'e1', request_id: 'version-confirm-' + CAND.slice(0, 40) });
  expect(JSON.stringify(await page.locator('main').innerText())).not.toContain(CAND);          // no raw id in visible text
});

test('T04.99 a version last tested on other questions asks to test first', async ({ page }) => {
  await page.route('**/api/workspaces/ws1/events**', route => route.abort());
  await page.route('**/api/workspaces/ws1/improvement**', route => route.fulfill({ json: new URL(route.request().url()).pathname.endsWith('/alerts')
    ? [] : improvement({ improve: decision('evaluate_baseline', 'The test questions changed after this version was last tested. Test it again before an improvement.'), candidates: [] }) }));
  await page.goto('/e2e/designer-cards.html?card=improve');
  await page.getByRole('button', { name: 'Test my agent first' }).click();
  expect((await asked(page))[0]).toContain('run the tests');
  await expect(page.getByText('Versions made for you')).toHaveCount(0);
});

test('a self-test that graded none of its answers offers no improvement and says there is nothing to improve from yet', async ({ page }) => {
  await page.route('**/api/workspaces/ws1/events**', route => route.abort());
  await page.route('**/api/workspaces/ws1/improvement**', route => route.fulfill({ json: new URL(route.request().url()).pathname.endsWith('/alerts')
    ? [] : improvement({ improve: decision('nothing', 'The latest self-test graded none of its answers, so there is nothing to improve from yet. Run the self-test again.'), candidates: [] }) }));
  await page.goto('/e2e/designer-cards.html?card=improve');
  const panel = page.getByRole('region', { name: 'Improve your agent' });
  await expect(panel.getByText('The latest self-test graded none of its answers, so there is nothing to improve from yet. Run the self-test again.').first()).toBeVisible();
  await expect(panel.getByRole('button', { name: 'Start improving' })).toBeDisabled();
  expect(await asked(page)).toEqual([]);
  // in Persian the host's fixed sentence has its own words, never the English
  await page.goto('/e2e/designer-cards.html?card=improve&lang=fa');
  await expect(page.getByText('آخرین خودآزمایی هیچ‌یک از پاسخ‌هایش را ارزیابی نکرد، پس هنوز چیزی برای بهتر کردن وجود ندارد. خودآزمایی را دوباره اجرا کنید.').first()).toBeVisible();
  await expect(page.getByText('The latest self-test graded none of its answers')).toHaveCount(0);
});

const STARTED = '2026-11-24T06:30:00+00:00';
const whenEn = new Date(STARTED).toLocaleString();

test('04.99 the panel says what the engine recorded as running, with its start time, and nothing can be started meanwhile', async ({ page }) => {
  await page.route('**/api/workspaces/ws1/events**', route => route.abort());
  await page.route('**/api/workspaces/ws1/improvement**', route => {
    const path = new URL(route.request().url()).pathname.replace('/api/workspaces/ws1/improvement', '');
    if (path === '/alerts') return route.fulfill({ json: [] });
    if (path === '') return route.fulfill({ json: improvement({ improve: decision('nothing', 'An improvement is already running.'),
      running: { kind: 'improvement', started_at: STARTED } }) });
    return route.fulfill({ json: review() });
  });
  await page.goto('/e2e/designer-cards.html?card=improve');
  const panel = page.getByRole('region', { name: 'Improve your agent' });
  await expect(panel.getByText(`An improvement round is running, started ${whenEn}.`, { exact: true }).first()).toBeVisible();
  await expect(panel.getByRole('button', { name: 'Start improving' })).toBeDisabled();
  await expect(panel.getByRole('button', { name: 'Try this version' })).toBeDisabled();
  expect(await asked(page)).toEqual([]);
  await page.route('**/api/workspaces/ws1/improvement**', route => route.fulfill({ json: new URL(route.request().url()).pathname.endsWith('/alerts') ? []
    : improvement({ improve: decision('nothing', 'A self-test is already running.'), running: { kind: 'self_test', started_at: STARTED } }) }));
  await page.reload();
  await expect(panel.getByText(`A self-test is running, started ${whenEn}.`, { exact: true })).toBeVisible();
  await expect(panel.getByRole('button', { name: 'Start improving' })).toBeDisabled();
});

test('what the platform does by itself after or before a self-test is said as that, never as an improvement round somebody started', async ({ page }) => {
  let running: unknown = null;
  await page.route('**/api/workspaces/ws1/events**', route => route.abort());
  await page.route('**/api/workspaces/ws1/improvement**', route => route.fulfill({ json: new URL(route.request().url()).pathname.endsWith('/alerts') ? []
    : improvement({ improve: decision('nothing', 'An improvement is already running.'), running }) }));
  const panel = page.getByRole('region', { name: 'Improve your agent' });
  for (const [kind, sentence] of [['diagnosis', 'The platform is looking into the questions that did not pass'], ['test_questions', 'The platform is writing test questions']]) {
    running = { kind, started_at: STARTED };
    await page.goto('/e2e/designer-cards.html?card=improve');
    await expect(panel.getByText(`${sentence}, started ${whenEn}.`, { exact: true }).first()).toBeVisible();
    await expect(panel.getByText(/improvement round|A self-test is running/)).toHaveCount(0);
    await expect(panel.getByRole('button', { name: 'Start improving' })).toBeDisabled();
    if (process.env.SHOT_DIR) await panel.screenshot({ path: `${process.env.SHOT_DIR}/improve-${kind}-en.png` });
    // a run whose start cannot be read is said without a time
    running = { kind, started_at: null };
    await page.reload();
    await expect(panel.getByText(`${sentence}.`, { exact: true }).first()).toBeVisible();
  }
  running = { kind: 'diagnosis', started_at: null };
  await page.goto('/e2e/designer-cards.html?card=improve&lang=fa');
  await expect(page.getByText('پلتفرم دارد پرسش‌هایی را که قبول نشدند بررسی می‌کند.', { exact: true }).first()).toBeVisible();
  if (process.env.SHOT_DIR) await page.screenshot({ path: `${process.env.SHOT_DIR}/improve-diagnosis-fa.png` });
});

test('04.99 a start refused as already running is that same sentence, not the generic error', async ({ page }) => {
  let running: unknown = null;
  await page.route('**/api/workspaces/ws1/events**', route => route.abort());
  await page.route('**/api/workspaces/ws1/improvement**', route => {
    const request = route.request();
    const path = new URL(request.url()).pathname.replace('/api/workspaces/ws1/improvement', '');
    if (request.method() === 'POST') { running = { kind: 'improvement', started_at: STARTED };
      return route.fulfill({ status: 409, json: { detail: { code: 'already_running', message: 'This agent is already being worked on.' } } }); }
    if (path === '/alerts') return route.fulfill({ json: [] });
    if (path === '') return route.fulfill({ json: improvement({ running }) });
    return route.fulfill({ json: review() });
  });
  await page.goto('/e2e/designer-cards.html?card=improve');
  const version = page.getByRole('region', { name: 'Version A' });
  await version.getByRole('button', { name: 'Try this version' }).click();
  await expect(version.getByText(`An improvement round is running, started ${whenEn}.`, { exact: true })).toBeVisible();
  await expect(version.getByText('That could not be done. Read the version again and retry.')).toHaveCount(0);
  await expect(version.getByRole('button', { name: 'Try this version' })).toBeDisabled();
});

test('D6 the build card shows each named query in words with its exact SQL as text', async ({ page }) => {
  const sql = 'SELECT tenant_id, total FROM orders WHERE total > %(floor)s <img src=x onerror="window.sqlXss=1">';
  const description = JSON.stringify({ build_profile: { profile: 'act' }, metadata: { profile: 'act', model: 'p:m' },
    kept_queries: [{ module: 'agentogami_kept_' + 'a'.repeat(64), name: 'order_totals', declaration: {
      binding: { credential: 'orders' }, query: { name: 'order_totals', sql, tenant_scoped: true, tenant_column: 'tenant_id', row_cap: 2 } } },
      { name: 'malformed' }] });
  const approval = { approval_id: 'ap1', op_id: 'op1', digest: 'd', tool_version: '1', requested_by: 'u1',
    reviewers: { role: 'client', not_requester: false }, decided_by: null, policy_revision: 1,
    expires_at: new Date(Date.now() + 600000).toISOString(), revision: 0, status: 'pending', run_id: 'r1',
    tool: 'brain.build_agent', description, args: {}, resource_key: null, allow_for_session: false };
  await page.goto(`/e2e/designer-cards.html?card=approval&approval=${encodeURIComponent(JSON.stringify(approval))}`);
  const section = page.getByRole('region', { name: 'Questions your agent may ask your database' });
  await expect(section).toContainText('order totals');
  await expect(section).toContainText('at most 2 rows');
  await expect(section).toContainText('only the rows of your own account (tenant_id)');
  await expect(section).toContainText('WHERE total > %(floor)s <img src=x onerror="window.sqlXss=1">');   // text, never markup
  await expect(page.locator('img')).toHaveCount(0);
  expect(await page.evaluate(() => (window as unknown as { sqlXss?: number }).sqlXss)).toBeUndefined();
  await expect(section.locator('strong')).toHaveCount(1);                                                // the malformed one is left out
});

// Right after a self-test that left one question ungraded the panel said "The baseline is not on the current approved set." and offered
// "Test my agent first". A finished self-test with a question that got no grade is said as that, and nothing offers to test again first.
test('a self-test with a question left ungraded says so, and never offers to test first', async ({ page }) => {
  const said = 'The self-test of this version has finished, but not every question got a grade, so there is no full result to improve from yet. You can still tell the Brain what to change.';
  await page.route('**/api/workspaces/ws1/events**', route => route.abort());
  await page.route('**/api/workspaces/ws1/improvement**', route => route.fulfill({ json: new URL(route.request().url()).pathname.endsWith('/alerts')
    ? [] : improvement({ improve: decision('nothing', said), candidates: [] }) }));
  await page.goto('/e2e/designer-cards.html?card=improve');
  const panel = page.getByRole('region', { name: 'Improve your agent' });
  await expect(panel.getByRole('status').first()).toHaveText(said);
  await expect(panel.getByRole('button', { name: 'Test my agent first' })).toHaveCount(0);
  await expect(panel.getByRole('button', { name: 'Start improving' })).toBeDisabled();
  await page.goto('/e2e/designer-cards.html?card=improve&lang=fa');
  await expect(page.getByText('خودآزمایی این نسخه تمام شده است', { exact: false }).first()).toBeVisible();
  await expect(page.getByText(said)).toHaveCount(0);
});
