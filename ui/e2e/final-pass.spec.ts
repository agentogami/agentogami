import { expect, test, type Page } from '@playwright/test';
import { host as agentHost, live, liveNow, wid } from './agent-page-fixtures';
import { journeyHost, moveTo, WS } from './journey-fixtures';

// Studio defects the final end-to-end pass found (usage units, the version card, settings limits, plural counts, the public page's
// step counts). The host is answered at the network edge; nothing reaches a real backend.

const spend = (amount: number) => ({ settled: { amount, currency: 'USD' }, held: { amount: 0, currency: 'USD' } });

async function usagePage(page: Page, paysIn: 'credits' | 'currency', path = '/usage', conversations = 1) {
  await page.route('**/v1/**', route => route.fulfill({ json: { pending: [], agents: [], workspaces: [] } }));
  await page.route('**/api/auth/session', route => route.fulfill({ json: { google: true, signed_in: true, email: 'sam@example.com', name: 'Sam' } }));
  await page.route('**/api/admin/tenants', route => route.fulfill({ status: 404, json: { error: 'not found' } }));
  await page.route(url => url.pathname === '/api/inbox', route => route.fulfill({ json: { count: 0, approvals: [], questions: [] } }));
  await page.route(url => url.pathname === '/api/home', route => route.fulfill({ json: { agents: [
    { workspace_id: 'ws_aaaaaaaaaaaa', name: 'Live helper', status: 'live', version: 1, spend: spend(1_400_000) },
    { workspace_id: 'ws_bbbbbbbbbbbb', name: 'Older draft', status: 'draft', version: null, spend: spend(530_000) },
    { workspace_id: 'ws_cccccccccccc', name: 'Newest draft', status: 'draft', version: null, spend: spend(490_000) },
  ] } }));
  await page.route(url => url.pathname === '/api/home/digest', route => route.fulfill({ json: { period: 'this_week', first_day: '2026-12-07',
    last_day: '2026-12-11', pays_in: paysIn, left_out: 0, agents: [
      { workspace_id: 'ws_aaaaaaaaaaaa', name: 'Live helper', state: 'measured', live: { state: 'ok', reason: null, message: null },
        numbers: { first_day: '2026-12-07', last_day: '2026-12-11', feedback: true, signals: true, conversations, answered: conversations, handed_off: 0,
          not_picked_up: 0, failed: 0, unfinished: 0, asked: 0, resolved: 0, said_no: 0, unconfirmed: 0, thumbs_up: 0, thumbs_down: 0, unsure: 0,
          people: 1, solved: 1, unhappy: 0, negative: 0, replies: 1, reply_p50_ms: 800, cost_micro: 420_000, currency: 'USD',
          first_word_calls: 1, first_word_p50_ms: 400 }, credits: paysIn === 'credits' ? 108 : null, solved_percent: null },
    ] } }));
  await page.goto(path);
}

// Final pass, row I01: the per-agent table's cost column mixed "$0.53", "$0.49" and a bare "108". One unit per column, named in its heading.
test('the per-agent usage column has one unit: credits for every row when the account pays in credits, a dash where none were measured', async ({ page }) => {
  await usagePage(page, 'credits');
  const table = page.getByRole('table').filter({ has: page.getByRole('columnheader', { name: 'Credits used' }) });
  await expect(table).toBeVisible();
  const rows = table.getByRole('row');
  await expect(rows.filter({ hasText: 'Live helper' })).toContainText('108 credits');
  for (const name of ['Older draft', 'Newest draft']) await expect(rows.filter({ hasText: name })).toContainText('—');
  expect(await table.innerText()).not.toContain('$');
});

test('the per-agent usage column is in dollars for every row when the host pays in currency', async ({ page }) => {
  await usagePage(page, 'currency');
  const table = page.getByRole('table').filter({ has: page.getByRole('columnheader', { name: 'Spend' }) });
  await expect(table.getByRole('row').filter({ hasText: 'Older draft' })).toContainText('$0.53');
  await expect(table.getByRole('row').filter({ hasText: 'Live helper' })).toContainText('$1.40');
  expect(await table.innerText()).not.toContain('credits');
});

// Final pass, row S1-G06: after a new build the header said "version 3 is built" while the card beside it still said "Version 2 is ready".
// The card read the version number once and never again. Both now follow the same state.
test('the version card follows the header: a newer build moves both to the same version number', async ({ page }) => {
  const state = await journeyHost(page, 'built');
  await page.goto(`/workspaces/${WS}/agent/design`);
  const card = page.getByRole('region', { name: 'Go live' });
  await expect(card.getByRole('heading', { name: 'Version 1 is ready to go live' })).toBeVisible({ timeout: 15_000 });
  moveTo(state, 'new-version');   // the designer built the next version (the host now says version 2 everywhere)
  const strip = page.getByRole('region', { name: 'Where things stand' }).locator('.status-strip-line');
  await expect(strip).toContainText('version 2 is built', { timeout: 20_000 });
  await expect(page.getByRole('heading', { name: 'Version 2 is ready' })).toBeVisible({ timeout: 20_000 });   // the card beside it (a "New version" card)
  await expect(page.getByText('Version 1 is ready')).toHaveCount(0);
});

// Final pass, row B11: Settings said "v1 · LIVE core only — no optional capabilities" (internal wording), and the daily spending limit the
// build card showed was nowhere in Settings or on the live card. Both now: plain words, and the approved limits shown read-only.
const builtCard = { role: 'assistant', parts: [{ kind: 'build', id: 'run-1:1:0:build', decision: 'approved', purpose: 'Answer questions about orders',
  knowledge_sources: ['Shop pages'], connections: [], per_run_cap: 'USD 0.80', per_day_cap: 'USD 5.00', self_test_cap: 'USD 1.00', decided_at: '2026-12-11T07:30:00+00:00' }] };
async function settingsOf(page: Page, language: 'en' | 'fa' = 'en') {
  if (language === 'fa') await page.addInitScript(() => localStorage.setItem('agentogami_studio_language', 'fa'));
  await agentHost(page, { live: liveNow(), current: { resolved: { v: 1, enabled_cards: [], auto_enabled: [] }, version: 1 } });
  await page.route(`**/api/workspaces/${wid}/brain/transcript`, route => route.fulfill({ json: { session_id: `brain:${wid}`, latest_run_id: 'run-1', messages: [builtCard] } }));
  await page.goto(`/workspaces/${wid}/agent/settings`);
}

test('Settings names the approved daily spending limit, and the versions line says nothing technical', async ({ page }) => {
  await settingsOf(page);
  const limits = page.getByRole('region', { name: 'Spending limits' });
  await expect(limits).toContainText('Daily spending limit');
  await expect(limits).toContainText('USD 5.00');
  await expect(limits).toContainText('Spending limit per answer');
  const versions = page.getByRole('region', { name: 'Versions' });
  await expect(versions).toContainText('Version 1 · live');
  const text = await page.locator('body').innerText();
  expect(text).not.toMatch(/core only|optional capabilities|LIVE\b/);
});

test('Settings in Persian names the daily limit in Persian words, right to left', async ({ page }) => {
  await settingsOf(page, 'fa');
  const limits = page.getByRole('region', { name: 'سقف هزینه', exact: true });
  await expect(limits).toContainText('USD 5.00');
  expect(await page.evaluate(() => document.documentElement.dir)).toBe('rtl');
});

test('an agent whose approved card showed no daily limit shows no empty limits block', async ({ page }) => {
  await agentHost(page, { live: liveNow(), current: { resolved: null, version: 1 } });
  await page.route(`**/api/workspaces/${wid}/brain/transcript`, route => route.fulfill({ json: { session_id: `brain:${wid}`, latest_run_id: 'run-1', messages: [
    { role: 'assistant', parts: [{ ...builtCard.parts[0], per_day_cap: undefined }] }] } }));
  await page.goto(`/workspaces/${wid}/agent/settings`);
  await expect(page.getByRole('region', { name: 'Versions' })).toBeVisible();
  await expect(page.getByRole('region', { name: 'Spending limits' })).toHaveCount(0);
});

// Final pass, row J13: "1 conversations this week". A count of one reads in the singular, in English; Persian does not inflect.
for (const [count, words] of [[1, '1 conversation this week'], [2, '2 conversations this week']] as const) {
  test(`the agent card says "${words}"`, async ({ page }) => {
    await usagePage(page, 'credits', '/', count);
    const card = page.getByRole('region', { name: 'Live helper', exact: true });
    await expect(card).toContainText(words);
    if (count === 1) await expect(card).not.toContainText('1 conversations');
  });
}

test('the agent card in Persian says one conversation in Persian words', async ({ page }) => {
  await page.addInitScript(() => localStorage.setItem('agentogami_studio_language', 'fa'));
  await usagePage(page, 'credits', '/', 1);
  await expect(page.getByRole('region', { name: 'Live helper', exact: true })).toContainText('۱ گفتگو در این هفته');
});
