import { expect, test, type Page } from '@playwright/test';
import { switchView } from './view-as';

// 05.25 / 04.99: Try on sample data (Try & runs) and the Improve panel (Quality) are on the Agent page in BOTH views.
const wid = 'ws_123456789abc';
const CAND = 'd'.repeat(64);
const blueprint = (connections: string) => ({ source_hash: null, spec_hash: null, build_identity: null, changed_since_build: false,
  steps: [], ready_count: 0, missing: [], attention_count: 0, fingerprint: `bp-${connections}`,
  tiles: ['purpose', 'knowledge', 'connections', 'actions', 'guardrails', 'model'].map(key => ({ key, summary: key, explanation: '', origin: 'fixture',
    state: key === 'connections' ? connections : 'not_started' })) });

async function host(page: Page) {
  const writes: string[] = [];
  page.on('request', request => { if (request.method() !== 'GET') writes.push(request.method() + ' ' + request.url()); });
  await page.addInitScript(() => localStorage.setItem('agentogami_token', 'mounts-test-token'));
  await page.route('**/api/home', route => route.fulfill({ json: { agents: [{ workspace_id: wid, name: 'Returns helper', status: 'draft', version: null, spend: null }] } }));
  await page.route('**/api/workspaces', route => route.fulfill({ json: { workspaces: [{ workspace_id: wid, client_agent_id: 'agent-old' }] } }));
  await page.route('**/api/inbox', route => route.fulfill({ json: { count: 0, approvals: [], questions: [] } }));
  await page.route(url => url.pathname === '/api/feedback/settings', route => route.fulfill({ json: { deployment: true, effective: true } }));
  await page.route('**/api/workspaces/*/**', route => {
    const path = new URL(route.request().url()).pathname;
    return route.fulfill({ json: path.endsWith('/brain/transcript') ? { session_id: `brain:${wid}`, latest_run_id: null, messages: [] }
      : path.endsWith('/mode') ? { session_id: `brain:${wid}`, selected_mode: 'chat', updated_at: null }
      : path.endsWith('/composition') ? { report: { ok: false, refusals: [], composition: null, validation: null } }
      : { workspace_id: wid, client_agent_id: null } });
  });
  // The sample world is for an agent that asked for a connection: the Connections tile is "needs you" here.
  await page.route('**/api/workspaces/*/blueprint', route => route.fulfill({ json: blueprint('needs_you') }));
  await page.route('**/api/workspaces/*/quality', route => route.fulfill({ json: { report: null, coverage: { untested_tiles: [], untested_evidence_settings: null } } }));
  await page.route('**/api/workspaces/*/quality/starters', route => route.fulfill({ json: { questions: [] } }));
  await page.route('**/api/workspaces/*/sample-world', route => route.fulfill({ json: { provenance: 'synthetic:agentogami-demo-v1', made_up: true, built: true,
    tables: [{ name: 'orders', columns: ['id', 'status'], rows: [{ id: 1, status: 'pending' }] }] } }));
  await page.route('**/api/workspaces/*/improvement**', route => route.fulfill({ json: new URL(route.request().url()).pathname.endsWith('/alerts') ? []
    : { improve: { action: 'start_improvement', reason: 'The latest self-test ran on the current test set, so this agent can be improved now.' }, new_set_version: { action: 'nothing', reason: 'x' },
        weekly: { action: 'nothing', reason: 'x' }, weekly_scheduled: false, baseline_evaluation_id: 'e1', candidates: [] } }));
  await page.route('**/v1/**', route => route.fulfill({ json: { tools: [], secrets: [], diffs: [], choices: [], content: '', pending: [], agents: [], workspaces: [] } }));
  return writes;
}

async function chooseView(page: Page, view: 'Simple' | 'Advanced') {
  await switchView(page, view === 'Advanced' ? 'advanced' : 'simple');
}

for (const view of ['Simple', 'Advanced'] as const) {
  test(`T05.25 Try on sample data is on Try & runs in ${view} and only drafts a request for the designer`, async ({ page }) => {
    const writes = await host(page);
    await page.goto(`/workspaces/${wid}/agent/try`);
    await chooseView(page, view);
    const card = page.getByRole('region', { name: 'Try on sample data', exact: true });
    await expect(card.getByRole('table', { name: 'Sample orders' })).toBeVisible();
    await expect(page.getByText('Sample data trials are not available yet.')).toHaveCount(0);
    const box = page.getByRole('textbox', { name: 'Message your designer' });
    await expect(box).toBeHidden();
    await card.getByRole('button', { name: 'Try on sample data', exact: true }).click();
    await expect(box).toBeVisible();
    await expect(box).toHaveValue(/made-up sample data/);
    expect(writes).toEqual([]);                                           // the click drafts; nothing is sent or started
  });

  test(`T04.99 the Improve panel is on the Quality tab in ${view}`, async ({ page }) => {
    const writes = await host(page);
    await page.goto(`/workspaces/${wid}/agent/quality`);
    await chooseView(page, view);
    const panel = page.getByRole('region', { name: 'Improve your agent', exact: true });
    await expect(panel.getByText('The latest self-test ran on the current test set, so this agent can be improved now.')).toBeVisible();
    await panel.getByRole('button', { name: 'Start improving', exact: true }).click();
    await expect(page.getByRole('textbox', { name: 'Message your designer' })).toHaveValue(/improve my agent from its last test results/);
    expect(writes).toEqual([]);
  });
}

// Final pass round 7: a built agent that was never tested (no approved test set yet) offered "Start improving" beside "There is no
// approved test set yet" here, while the Tests panel offered "Test my agent first". Both say and offer the same now.
test('a never-tested agent: Advanced Tests says what the Tests panel says and offers "Test my agent first", which fills the message box', async ({ page }) => {
  const writes = await host(page);
  await page.route('**/api/workspaces/*/improvement**', route => route.fulfill({ json: new URL(route.request().url()).pathname.endsWith('/alerts') ? []
    : { improve: { action: 'nothing', reason: 'There is no approved test set yet.' }, new_set_version: { action: 'nothing', reason: 'x' },
        weekly: { action: 'nothing', reason: 'x' }, weekly_scheduled: false, baseline_evaluation_id: null, candidates: [] } }));
  await page.goto(`/workspaces/${wid}/agent/quality`);
  const panel = page.getByRole('region', { name: 'Improve your agent', exact: true });
  await expect(panel.getByRole('status')).toHaveText('It has not been tested yet. Your designer writes the test questions and runs the self-test: Test my agent first asks it in your message box.');
  await expect(panel.getByRole('button', { name: 'Start improving' })).toHaveCount(0);
  await expect(panel).not.toContainText('There is no approved test set yet');
  await panel.getByRole('button', { name: 'Test my agent first', exact: true }).click();
  await expect(page.getByRole('textbox', { name: 'Message your designer' })).toHaveValue('Please run the tests on my built agent so we have a starting point to improve from.');
  expect(writes).toEqual([]);
});

//  (live ra1-uc22): the weekly button offers one weekly run of the approved set, never the card's whole cap; with a card and no
// approved set it says why instead of offering anything. The press sends exactly the amount shown.
test(' the weekly check offers one run of the approved set, and nothing before a set is approved', async ({ page }) => {
  await host(page);
  let weekly: Record<string, unknown> = { on: false, cap: null, at: null, card_cap: { amount: 37_740_000, currency: 'USD' }, offer: null };
  const sent: unknown[] = [];
  await page.route('**/api/workspaces/*/quality/weekly', route => {
    if (route.request().method() === 'PUT') sent.push(route.request().postDataJSON());
    return route.fulfill({ json: weekly });
  });
  await page.goto(`/workspaces/${wid}/agent/quality`);
  const panel = page.getByRole('region', { name: 'Improve your agent', exact: true });
  await expect(panel.getByText('The weekly check can be turned on once a test set is approved: there is nothing to check yet.')).toBeVisible();
  await expect(panel.getByRole('button', { name: /Turn on the weekly check/ })).toHaveCount(0);
  weekly = { ...weekly, offer: { amount: 13_520_000, currency: 'USD' } };
  await page.reload();
  const on = panel.getByRole('button', { name: 'Turn on the weekly check (at most $13.52 a week)', exact: true });
  await expect(on).toBeVisible();
  await on.click();
  await expect.poll(() => sent.length).toBe(1);
  expect(sent[0]).toMatchObject({ on: true, cap: 13_520_000, currency: 'USD' });
});

// beside the weekly cap, what one weekly run usually costs, so the ceiling is not read as the price
test(' the weekly check says what a run usually costs beside its cap, before and after it is on', async ({ page }) => {
  await host(page);
  let weekly: Record<string, unknown> = { on: false, cap: null, at: null, card_cap: { amount: 37_740_000, currency: 'USD' },
    offer: { amount: 13_520_000, currency: 'USD' }, usual: { amount: 600_000, currency: 'USD' } };
  await page.route('**/api/workspaces/*/quality/weekly', route => route.fulfill({ json: weekly }));
  await page.goto(`/workspaces/${wid}/agent/quality`);
  const panel = page.getByRole('region', { name: 'Improve your agent', exact: true });
  await expect(panel.getByText('A weekly check of this size usually costs about $0.60. It can never cost more than $13.52 a week; what is not used is not charged.', { exact: true })).toBeVisible();
  weekly = { ...weekly, on: true, cap: { amount: 13_000_000, currency: 'USD' } };
  await page.reload();
  await expect(panel.getByText(/It can never cost more than \$13\.00 a week/)).toBeVisible();
  weekly = { ...weekly, usual: null };
  await page.reload();
  await expect(panel.getByText(/usually costs/)).toHaveCount(0);
});

// Final pass round 7: in Persian the weekly check's money read "USD 24.47" with Latin letters and digits; it is money in Persian now
test('the weekly check\'s money reads as money in Persian, with Persian digits and no currency code', async ({ page }) => {
  await page.addInitScript(() => localStorage.setItem('agentogami_studio_language', 'fa'));
  await host(page);
  await page.route('**/api/workspaces/*/quality/weekly', route => route.fulfill({ json: { on: false, cap: null, at: null,
    card_cap: { amount: 37_740_000, currency: 'USD' }, offer: { amount: 24_470_000, currency: 'USD' }, usual: { amount: 600_000, currency: 'USD' } } }));
  await page.goto(`/workspaces/${wid}/agent/quality`);
  const button = page.getByRole('button', { name: /بررسی هفتگی/ });
  await expect(button).toContainText('۲۴٫۴۷');
  const usual = page.getByText(/معمولاً حدود/);
  await expect(usual).toContainText('۰٫۶۰');
  for (const text of [button, usual]) {
    await expect(text).not.toContainText('USD');
    await expect(text).not.toContainText('24.47');
  }
});
