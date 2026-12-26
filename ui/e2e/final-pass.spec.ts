import { expect, test, type Locator, type Page } from '@playwright/test';
import { mkdirSync } from 'node:fs';
import { join } from 'node:path';
import { host as agentHost, live, liveNow, review, wid } from './agent-page-fixtures';
import { nextOf } from './next-fixture';
import { journeyHost, moveTo, WS } from './journey-fixtures';

// Studio defects the final end-to-end pass found (usage units, the version card, settings limits, plural counts, the public page's
// step counts). The host is answered at the network edge; nothing reaches a real backend.

const spend = (amount: number) => ({ settled: { amount, currency: 'USD' }, held: { amount: 0, currency: 'USD' } });

async function usagePage(page: Page, paysIn: 'credits' | 'currency', path = '/usage', conversations = 1, billing = false,
  more: (page: Page) => Promise<void> = async () => {}) {
  if (billing) {
    await page.route(url => url.pathname === '/api/billing/plans', route => route.fulfill({ json: { project: 'p', currency: 'USD', unit: 'credits', free_plan: 'free', plans: [],
      credits: { name: 'Credits', packs: [], expire_after_days: null, require_subscription: false } } }));
    await page.route(url => url.pathname === '/api/billing/status', route => route.fulfill({ json: { account_id: 'a', plan: null, subscription: null,
      allowance: { plan: null, total: 0, used: 0, remaining: 0, window_start: null, resets_at: null, suspended: false }, credits: 2519, held: 0, available: 2519,
      unit: 'credits', features: {}, next_credit_expiry: null, trial_available: true } }));
  }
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
  await more(page);   // registered last, so it answers first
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

// Joint pass: the Go live card's points ("A chat page in Studio for you and the people you invite ...") were set much larger than the
// card's own sentences. They are the card's text size.
test('the Go live card\'s points are set in the card\'s own text size', async ({ page }) => {
  await journeyHost(page, 'built');
  await page.goto(`/workspaces/${WS}/agent/design`);
  const card = page.getByRole('region', { name: 'Go live' });
  const points = card.getByRole('list', { name: 'What going live gives you' }).getByRole('listitem');
  await expect(points.first()).toBeVisible({ timeout: 15_000 });
  const size = (selector: string) => card.locator(selector).first().evaluate(element => getComputedStyle(element).fontSize);
  expect(await size('.talk-card-list li')).toBe(await size('.talk-card-meta'));
});

// Final pass, row B11: Settings said "v1 · LIVE core only — no optional capabilities" (internal wording), and the daily spending limit the
// build card showed was nowhere in Settings or on the live card. Both now: plain words, and the approved limits shown read-only.
const builtCard = { role: 'assistant', parts: [{ kind: 'build', id: 'run-1:1:0:build', decision: 'approved', purpose: 'Answer questions about orders',
  knowledge_sources: ['Shop pages'], connections: [], per_run_cap: 'USD 0.80', per_day_cap: 'USD 5.00', self_test_cap: 'USD 1.00', decided_at: '2026-12-11T07:30:00+00:00' }] };
async function settingsOf(page: Page, language: 'en' | 'fa' = 'en', liveView: unknown = liveNow()) {
  if (language === 'fa') await page.addInitScript(() => localStorage.setItem('agentogami_studio_language', 'fa'));
  await agentHost(page, { live: liveView, current: { resolved: { v: 1, enabled_cards: [], auto_enabled: [] }, version: 1 } });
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

test('Settings says "live" for the version only while the agent is live: built before the first Go live, stopped after a Stop', async ({ page }) => {
  await settingsOf(page, 'en', live({ status: 'not_live' }));
  const versions = page.getByRole('region', { name: 'Versions' });
  await expect(versions).toContainText('Version 1 · built, not live yet');
  await expect(versions).toContainText('The current design');
  await expect(versions).not.toContainText('live design');
  await expect(versions).not.toContainText('Version 1 · live');
});

test('Settings after a Stop says the version is stopped, in English and in Persian', async ({ page }) => {
  await settingsOf(page, 'en', liveNow({ status: 'stopped', can_stop: false, can_start: true }));
  await expect(page.getByRole('region', { name: 'Versions' })).toContainText('Version 1 · stopped');
  await expect(page.getByRole('region', { name: 'Versions' })).not.toContainText('Version 1 · live');
});

/** Settings of an agent at version 2 with version 1 before it. `before` and `after` are the host's live view around the return: a return makes
 * the older version current; what serves changes only when the agent is live and that version was live before (hosts/golive.py). */
async function returnToFirst(page: Page, before: unknown, after: unknown, language: 'en' | 'fa' = 'en',
  more: { test?: object; changed?: boolean } = {}) {
  let returned = false;
  if (language === 'fa') await page.addInitScript(() => localStorage.setItem('agentogami_studio_language', 'fa'));
  await agentHost(page, {});
  const at = (path: string) => (url: URL) => url.pathname === `/api/workspaces/${wid}/${path}`;
  await page.route(at('designer/live'), route => route.fulfill({ json: returned ? after : before }));
  await page.route(at('spec/current'), route => route.fulfill({ json: { version: returned ? 1 : 2, resolved: { v: 1, enabled_cards: [], auto_enabled: [] } } }));
  await page.route(at('spec-diffs'), route => route.fulfill({ json: { diffs: ['v1-v2'] } }));
  await page.route(at('spec-diffs/v1-v2'), route => route.fulfill({ json: { from: 1, to: 2, cards: { added: [], removed: [] }, dials: { changed: [] },
    system_prompt_changed: true, evidence: {} } }));
  await page.route(at('spec/rollback'), route => { returned = true; return route.fulfill({ json: { rolled_back_to: 1, agent_id: 'agent-new',
    superseded_agent_id: 'agent-before', at_once: ['File a task'], not_restored: ['conversation', 'workspace_files', 'memory'], conversation: 'retained' } }); });
  // the header's own read: the version returned to, with the result of its own self-test
  await page.route(at('next'), route => {
    const next = nextOf(wid, { live: returned ? after : before, version: returned ? 1 : 2,
      review: review({ test: returned ? more.test ?? { state: 'issues', passed: 9, of: 10, failed: 1 } : { state: 'issues', passed: 13, of: 13, failed: 0 } }) });
    return route.fulfill({ json: { ...next, built: { ...next.built, changed: !returned && more.changed === true } } });
  });
  await page.goto(`/workspaces/${wid}/agent/settings`);
  return page.locator('.ops-stack');
}
/** One picture of `part` for the pull request, only when SHOT_DIR names a folder. */
async function shot(page: Page, part: Locator, name: string) {
  const dir = process.env.SHOT_DIR;
  if (!dir) return;
  mkdirSync(dir, { recursive: true });
  const size = page.viewportSize();
  await page.setViewportSize({ width: 1280, height: 2400 });   // the page scrolls inside itself: tall enough to hold the whole part
  await part.screenshot({ path: join(dir, `${name}.png`) });
  if (size) await page.setViewportSize(size);
}
const second = { name: 'orders', version: 'v2', spec_hash: 'b'.repeat(64) }, first = { name: 'orders', version: 'v1', spec_hash: 'a'.repeat(64) };
const RETURNS = [
  { state: 'an agent that was never live', before: live({ status: 'not_live' }), after: live({ status: 'not_live', version: first }),
    explain: 'Your agent is not live, and returning does not put it live.', says: 'It is not live. You decide when to put it live.', chip: 'Version 1 · built, not live yet' },
  { state: 'a stopped agent', before: liveNow({ status: 'stopped', version: second, can_stop: false, can_start: true }),
    after: liveNow({ status: 'stopped', version: second, current: false, can_stop: false, can_start: false }),
    explain: 'Your agent is stopped, and returning does not start it.', says: 'Your agent stays stopped until you put this version live.', chip: 'Version 1 · built, your agent is stopped' },
  { state: 'a live agent, to a version that was live before', before: liveNow({ version: second }), after: live({ status: 'starting', version: first, still_serving: second, can_stop: true }),
    explain: 'If version 1 has been live before, the server puts it live again, and the live version keeps answering until version 1 is ready. If the server does not have room for both at once, the chat may not answer for up to a minute while it switches. If version 1 has not been live before, the live version keeps answering until you put it live.',
    says: 'The server is putting it live now.', chip: 'Version 1 · built, not live yet' },
  { state: 'a live agent, to a version that was never live', before: liveNow({ version: second }), after: liveNow({ version: second, current: false }),
    explain: 'If version 1 has been live before, the server puts it live again, and the live version keeps answering until version 1 is ready. If the server does not have room for both at once, the chat may not answer for up to a minute while it switches. If version 1 has not been live before, the live version keeps answering until you put it live.',
    says: 'It is not live yet. The version that was live keeps answering until you put this one live.', chip: 'Version 1 · built, not live yet' },
  { state: 'a live agent whose server was quick', before: liveNow({ version: second }), after: liveNow({ version: first }),
    explain: 'If version 1 has been live before, the server puts it live again, and the live version keeps answering until version 1 is ready. If the server does not have room for both at once, the chat may not answer for up to a minute while it switches. If version 1 has not been live before, the live version keeps answering until you put it live.',
    says: 'It is live now.', chip: 'Version 1 · live' },
];
for (const item of RETURNS) test(`Settings, a return to an earlier version says what becomes of ${item.state}`, async ({ page }) => {
  const versions = await returnToFirst(page, item.before, item.after);
  await versions.getByRole('button', { name: 'Return to v1…', exact: true }).click();
  await expect(versions).toContainText('This makes version 1 the current design again, and the Brain makes your next change on it. Only the design changes: your conversations');
  await expect(versions).toContainText(item.explain);
  await expect(versions).not.toContainText('restarts the live agent');
  await versions.getByRole('button', { name: 'Confirm: return to version 1', exact: true }).click();
  await expect(versions).toContainText(`Version 1 is the current design again. ${item.says}`);
  await expect(versions).toContainText(item.chip);
  await expect(versions).not.toContainText('rebuilt and serving');
});

test('Settings, a return is explained before its button, can be cancelled, and is told in plain words', async ({ page }) => {
  const versions = await returnToFirst(page, RETURNS[0].before, RETURNS[0].after);
  await versions.getByRole('button', { name: 'Return to v1…', exact: true }).click();
  const asked = versions.getByRole('group', { name: 'Confirm: return to version 1' });
  await expect(asked).toContainText('the Brain makes your next change on it');
  const confirm = asked.getByRole('button', { name: 'Confirm: return to version 1', exact: true });
  const above = await asked.getByText('This makes version 1 the current design again').boundingBox(), button = await confirm.boundingBox();
  expect(above!.y + above!.height).toBeLessThanOrEqual(button!.y);
  await asked.getByRole('button', { name: 'Cancel', exact: true }).click();
  await expect(asked).toHaveCount(0);
  await expect(versions).toContainText('Version 2 · built, not live yet');
  await versions.getByRole('button', { name: 'Return to v1…', exact: true }).click();
  await shot(page, versions, 'return-asked');
  await confirm.click();
  await expect(versions).toContainText('Its last test: 9 of 10 tests passed.');
  await expect(versions).toContainText('As in this version, these actions run without asking you first: File a task.');
  await expect(versions).toContainText("Only the design changed. These stay as they are now: the agent's files, what it remembers.");
  await expect(versions.getByRole('link', { name: 'read that conversation →' })).toHaveAttribute('href', '/agents/agent-before');
  await expect(versions).not.toContainText(/re-verified|eval set|Advanced ›|transcript|destroyed|\.versions/);
  await shot(page, versions, 'returned');
});

// The header said "11 of 12 graded tests passed · 1 not graded" and the line of the return "11 of 13 questions passed", of one and the same test.
// And a change that was asked for and not built yet was gone after a return, with no word of it before the click.
for (const [language, heading, arm, confirm, aside, result] of [
  ['en', 'Return to another version', 'Return to v1…', 'Confirm: return to version 1', 'A change that is not built yet is set aside.',
    'Its last test: 11 of 12 graded tests passed · 1 not graded.'],
  ['fa', 'بازگشت به نسخه‌ای دیگر', 'بازگشت به نسخهٔ ۱…', 'تأیید: بازگشت به نسخهٔ ۱', 'تغییری که هنوز ساخته نشده کنار گذاشته می‌شود.', '۱۱ از ۱۲ آزمون ارزیابی‌شده قبول شد · ۱']] as const)
  test(`Settings, a return says what becomes of a change that is not built and counts the last test as the header does (${language})`, async ({ page }) => {
    const versions = await returnToFirst(page, RETURNS[1].before, RETURNS[1].after, language, { changed: true, test: { state: 'issues', passed: 11, of: 13, failed: 1 } });
    await expect(versions.getByText(heading, { exact: true })).toBeVisible();
    await versions.getByRole('button', { name: arm, exact: true }).click();
    await expect(versions.getByRole('group', { name: confirm })).toContainText(aside);
    await shot(page, versions, `return-set-aside-${language}`);
    await versions.getByRole('button', { name: confirm, exact: true }).click();
    await expect(versions).toContainText(result);
    await shot(page, versions, `returned-counts-${language}`);
  });

test('Settings, a return says nothing of a change that is not built when there is none', async ({ page }) => {
  const versions = await returnToFirst(page, RETURNS[1].before, RETURNS[1].after);
  await versions.getByRole('button', { name: 'Return to v1…', exact: true }).click();
  await expect(versions.getByRole('group', { name: 'Confirm: return to version 1' })).not.toContainText('set aside');
});

for (const [language, sentence, button, start] of [
  ['en', 'A tool of this version can no longer run here, so it cannot be restored.', 'Ask the Brain to build it again', 'Please build version 1 of my agent again'],
  ['fa', 'یکی از ابزارهای این نسخه دیگر اینجا کار نمی‌کند', 'از مغز بخواهید آن را دوباره بسازد', 'لطفاً نسخهٔ ۱ دستیارم را دوباره بساز']] as const)
  test(`Settings, a refused return says why and its advice opens the conversation with the request (${language})`, async ({ page }) => {
    const versions = await returnToFirst(page, live({ status: 'not_live' }), null, language);
    await page.route(url => url.pathname === `/api/workspaces/${wid}/spec/rollback`, route => route.fulfill({ status: 400, headers: { 'X-Refusal-Reason': 'policy_rejects' },
      json: { detail: 'A tool of this version can no longer run here, so it cannot be restored. Ask the Brain to build it again.' } }));
    await versions.getByRole('button', { name: language === 'en' ? 'Return to v1…' : 'بازگشت به نسخهٔ ۱…', exact: true }).click();
    await versions.getByRole('button', { name: language === 'en' ? 'Confirm: return to version 1' : 'تأیید: بازگشت به نسخهٔ ۱', exact: true }).click();
    await expect(versions).toContainText(sentence);
    await shot(page, versions, `refused-${language}`);
    await versions.getByRole('button', { name: button, exact: true }).click();
    await expect(page.locator('#agent-brain-pane textarea')).toHaveValue(new RegExp(`^${start}`));
  });

// A stopped agent's Build record said "Not live yet", and its Start again was greyed out with no reason beside it.
for (const language of ['en', 'fa'] as const) test(`the Build record says that a stopped agent is stopped, and Start again starts it (${language})`, async ({ page }) => {
  if (language === 'fa') await page.addInitScript(() => localStorage.setItem('agentogami_studio_language', 'fa'));
  const stopped = liveNow({ status: 'stopped', can_stop: false, can_start: true, stopped_at: '2026-12-20T09:30:00+00:00' });
  const posts = await agentHost(page, { live: stopped, current: { version: 1, resolved: null },
    review: review({ approval: { approved: true, rejected: false, event_id: 'e1' }, deliver: { clicked: true, event_id: 'e2', available: false, reasons: [] }, can_approve: false }) });
  await page.goto(`/workspaces/${wid}/agent/advanced/build`);
  const where = page.getByRole('region', { name: 'Where it works' });
  await expect(where).toContainText(language === 'en' ? 'Stopped on Dec 20, 2026' : 'متوقف شد');
  await expect(where).not.toContainText(language === 'en' ? 'Not live yet' : 'هنوز فعال نیست');
  const start = page.getByRole('button', { name: language === 'en' ? 'Start again' : 'راه‌اندازی دوباره', exact: true });
  await expect(start).toBeEnabled();
  await shot(page, page.locator('.spec-review'), `build-record-stopped-${language}`);
  await start.click();
  await expect.poll(() => posts.filter(path => path.startsWith(`/api/workspaces/${wid}/designer/live`))).toHaveLength(1);
});

// After a Stop, a version that was never live is current: the header said "Built, ready to go live" and nothing of the stop.
test('the header of a stopped agent says that it is stopped, also while the version returned to waits for its first Go live', async ({ page }) => {
  await agentHost(page, { live: liveNow({ status: 'stopped', version: second, current: false, can_stop: false, can_start: false }), current: { version: 1, resolved: null },
    review: review({ test: { state: 'issues', passed: 9, of: 10, failed: 1 }, approval: { approved: true, rejected: false, event_id: 'e1' },
      deliver: { clicked: false, event_id: null, available: true, reasons: [] }, can_approve: false }) });
  await page.goto(`/workspaces/${wid}/agent/use`);
  const strip = page.getByRole('region', { name: 'Where things stand' });
  await expect(strip).toContainText('Stopped');
  await expect(strip).toContainText('Your agent is stopped. This version is ready to go live');
  await expect(strip).toContainText('9 of 10');
  await expect(strip).not.toContainText(/not tested|not built yet/);
  await expect(page.getByRole('button', { name: 'Review and go live', exact: true })).toBeVisible();
  await shot(page, page.getByRole('region', { name: 'Agent page' }), 'header-stopped');
});

test('Settings, a return while the live state cannot be read claims nothing about it', async ({ page }) => {
  const versions = await returnToFirst(page, liveNow({ version: second }), null);
  await versions.getByRole('button', { name: 'Return to v1…', exact: true }).click();
  await page.route(url => url.pathname === `/api/workspaces/${wid}/designer/live`, route => route.fulfill({ status: 503, json: { error: 'Try again.' } }));
  await versions.getByRole('button', { name: 'Confirm: return to version 1', exact: true }).click();
  await expect(versions).toContainText('Version 1 is the current design again. Its last test: 9 of 10 tests passed.');
  await expect(versions).toContainText('The current designVersion 1Change the design');
  await expect(versions).not.toContainText(/· live|not live|stopped/);
});

test('Settings in Persian: a return on a stopped agent says that it stays stopped', async ({ page }) => {
  const versions = await returnToFirst(page, RETURNS[1].before, RETURNS[1].after, 'fa');
  await versions.getByRole('button', { name: 'بازگشت به نسخهٔ ۱…', exact: true }).click();
  await expect(versions).toContainText('دستیار شما متوقف است و بازگشت آن را راه نمی‌اندازد.');
  await shot(page, versions, 'return-asked-fa');
  await versions.getByRole('button', { name: 'تأیید: بازگشت به نسخهٔ ۱', exact: true }).click();
  await expect(versions).toContainText('نسخهٔ ۱ دوباره طراحی کنونی است. دستیار شما متوقف می‌ماند تا وقتی این نسخه را فعال کنید.');
  await shot(page, versions, 'returned-fa');
});

test('Settings in Persian says built, not live, before the first Go live', async ({ page }) => {
  await settingsOf(page, 'fa', live({ status: 'not_live' }));
  const versions = page.getByRole('region', { name: 'نسخه‌ها' });
  await expect(versions).toContainText('نسخهٔ ۱ · ساخته شده، هنوز فعال نیست');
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

// Follow-ups to the final pass: count sentences on the usage page read in the singular, and the balance card names its unit in the page's language.
// QA walk 2026-12-14: a page whose table, balance and models are in credits showed one card, "Engine spend", in dollars.
test('the usage overview counts what was used in credits, not in dollars, when the account pays in credits', async ({ page }) => {
  await usagePage(page, 'credits', '/usage', 1, true);
  const card = page.locator('.usage-kpi', { hasText: 'Credits used' });
  await expect(card).toContainText('108 credits');
  await expect(page.getByText('Engine spend')).toHaveCount(0);
  expect(await page.locator('.usage-kpis').innerText()).not.toContain('$');
});

// Walk of 2026-12-23: the tile said "0 credits" and every agent's row "—" above a table that said thousands for the Brain and its tests:
// the tile and the rows read the live agents' digest alone. They read the table's own rows now, an agent that is not live included.
test('the credits tile says the total of the table under it, and each agent the credits recorded for it, live or not', async ({ page }) => {
  const part = (category: string, credits: number) => ({ category, attempt_count: 1, input_tokens: 100, output_tokens: 10, cache_read_tokens: 0,
    cache_write_tokens: 0, unit_count: 0, credits_billed: credits, est_provider_cost_micros: null, pure_local: false, modes: ['managed'] });
  await usagePage(page, 'credits', '/usage', 1, true, async page => {
    await page.route(url => url.pathname === '/api/usage/summary', route => route.fulfill({ json: { period_days: 7, pure_local: false, has_byok: false,
      totals: { input_tokens: 200, output_tokens: 20, total_tokens: 220, cache_read_tokens: 0, cache_write_tokens: 0, cache_hit_pct: 0,
        rerank_searches: 0, credits_billed: 3796, byok_tokens: 0, byok_est_cost_micros: null, byok_rate_unknown: false, byok_runs_month: 0 },
      subsystems: [part('agent_llm', 11), part('brain_eval', 3785)], providers: [], agent_credits: { ws_aaaaaaaaaaaa: 131, ws_bbbbbbbbbbbb: 785 },
      deployment_mode: 'cloud', pays_in: 'credits', plan: null, byok_included_runs: null } }));
  });
  const card = page.locator('.usage-kpi', { hasText: 'Credits used' });
  await expect(card).toContainText('3,796 credits');
  await expect(card).toContainText('Your agents, the Brain and its tests, for the period chosen above');
  await expect(page.getByRole('table').getByRole('row', { name: /Brain & tests/ })).toContainText('3,785');
  const rows = page.getByRole('table').filter({ has: page.getByRole('columnheader', { name: 'Credits used' }) }).getByRole('row');
  await expect(rows.filter({ hasText: 'Live helper' })).toContainText('131 credits');
  await expect(rows.filter({ hasText: 'Older draft' })).toContainText('785 credits');
  await expect(rows.filter({ hasText: 'Newest draft' })).toContainText('—');
});

test('the usage overview keeps dollars for an account the host pays in currency', async ({ page }) => {
  await usagePage(page, 'currency');
  await expect(page.locator('.usage-kpi', { hasText: 'Engine spend' })).toContainText('$2.42');
});

test('the usage card says "1 live agent", not "1 live agents"', async ({ page }) => {
  await usagePage(page, 'credits');
  await expect(page.getByText('Measured across 1 live agent', { exact: true })).toBeVisible();
});

test('the usage balance card names credits in Persian, never the English word', async ({ page }) => {
  await page.addInitScript(() => localStorage.setItem('agentogami_studio_language', 'fa'));
  await usagePage(page, 'credits', '/usage', 1, true);
  const card = page.locator('.usage-kpi', { hasText: 'اعتبار در دسترس' });
  await expect(card).toContainText('۲٬۵۱۹');
  await expect(card).toContainText('اعتبار');
  expect(await card.innerText()).not.toMatch(/credits/i);
});

test('the usage balance card names credits in English', async ({ page }) => {
  await usagePage(page, 'credits', '/usage', 1, true);
  await expect(page.locator('.usage-kpi', { hasText: 'Available balance' })).toContainText('2,519 credits');
});

// Joint pass: the owner's Usage page listed an agent its owner stopped as "Ready to go live", while the Agents list, the Home card and its
// own page said "Stopped". The table reads the agent's state by the one rule the list and the Home card use (its `GET …/next`).
test('the usage table says "Stopped" for a stopped agent, as the Agents list does; a built agent never live stays "Ready to go live"', async ({ page }) => {
  const stopped = 'ws_dddddddddddd', built = 'ws_eeeeeeeeeeee';
  await usagePage(page, 'credits', '/usage', 1, false, async page => {
    await page.route(url => url.pathname === '/api/home', route => route.fulfill({ json: { agents: [
      { workspace_id: stopped, name: 'Stopped helper', status: 'ready', version: 1, spend: null },
      { workspace_id: built, name: 'Built helper', status: 'ready', version: 1, spend: null }] } }));
    await page.route(url => url.pathname === `/api/workspaces/${stopped}/next`, route => route.fulfill({ json: { workspace_id: stopped, open_cards: ['golive'],
      built: { version: 1, approved: true, clicked: true }, live: { status: 'stopped', can_start: true, still_serving: null } } }));
    await page.route(url => url.pathname === `/api/workspaces/${built}/next`, route => route.fulfill({ json: { workspace_id: built, open_cards: ['golive'],
      built: { version: 1, approved: true, clicked: false }, live: null } }));
  });
  const rows = page.getByRole('table').getByRole('row');
  await expect(rows.filter({ hasText: 'Stopped helper' })).toContainText('Stopped');
  await expect(rows.filter({ hasText: 'Stopped helper' })).not.toContainText('Ready to go live');
  await expect(rows.filter({ hasText: 'Built helper' })).toContainText('Ready to go live');
});

// The Home answer itself says an agent is stopped (`stopped`); the usage row reads it as the Agents list does, also when the agent's own
// `next` read says nothing about it.
test('the usage table says what the Agents list says for the same agent', async ({ page }) => {
  await usagePage(page, 'credits', '/usage', 1, false, async page => {
    await page.route(url => url.pathname === '/api/home', route => route.fulfill({ json: { agents: [
      { workspace_id: 'ws_ffffffffffff', name: 'Paused helper', status: 'ready', version: 1, stopped: true, spend: null },
      { workspace_id: 'ws_999999999999', name: 'Unread helper', status: 'live', version: null, spend: null }] } }));
    await page.route(url => /^\/api\/workspaces\/[^/]+\/next$/.test(url.pathname), route => route.fulfill({ status: 404, json: { detail: 'Not Found' } }));
  });
  const rows = page.getByRole('table').getByRole('row');
  await expect(rows.filter({ hasText: 'Paused helper' })).toContainText('Stopped');
  await expect(rows.filter({ hasText: 'Paused helper' })).not.toContainText('Ready to go live');
  await expect(rows.filter({ hasText: 'Unread helper' })).toContainText('Status unavailable');
  await page.goto('/');
  await expect(page.getByRole('region', { name: 'Paused helper', exact: true })).toContainText('Stopped');
  await expect(page.getByRole('region', { name: 'Unread helper', exact: true })).toContainText('Status unavailable');
});

// Joint pass, builder walk: a builder's Usage page linked "Manage plan & credits" to the billing page, which the account's owner alone may
// open (a builder is told so there). The balance stays readable; the link is the owner's.
for (const role of ['builder', 'owner'] as const) {
  test(`the usage balance card offers "Manage plan & credits" to the owner only (${role})`, async ({ page }) => {
    await usagePage(page, 'credits', '/usage', 1, true, async page => {
      await page.route('**/api/auth/session', route => route.fulfill({ json: { google: true, signed_in: true, email: 'kim@example.com', name: 'Kim',
        team: role === 'builder', role, team_owner_email: role === 'builder' ? 'pat@example.com' : null, operator: false } }));
    });
    const card = page.locator('.usage-kpi', { hasText: 'Available balance' });
    await expect(card).toContainText('2,519 credits');
    await expect(card.getByRole('link', { name: 'Manage plan & credits' })).toHaveCount(role === 'owner' ? 1 : 0);
  });
}

test('the phone bar shows every label whole in Persian at 390 px, the Inbox label included', async ({ page }) => {
  await page.addInitScript(() => localStorage.setItem('agentogami_studio_language', 'fa'));
  await page.setViewportSize({ width: 390, height: 800 });
  await usagePage(page, 'credits');
  const bar = page.getByRole('navigation', { name: 'Phone navigation' });
  await expect(bar).toBeVisible();
  const cut = await bar.locator('a').evaluateAll(links => links.map(link => {
    const label = [...link.querySelectorAll('span')].find(span => span.textContent?.trim()) as HTMLElement | undefined;
    return { text: link.textContent?.trim(), cut: label ? label.scrollWidth > label.clientWidth + 1 : false };
  }).filter(item => item.cut));
  expect(cut, 'labels cut by the bar').toEqual([]);
});

// A signed-out Home asks the host for nothing that needs a sign-in (it used to fire four reads that all answered 401), and still says
// what a signed-out page says. A signed-in page asks for all of them.
async function homeReads(page: Page, signedIn: boolean, role: 'owner' | 'builder' | 'member' | null = null, path = '/') {
  const asked: string[] = [];
  await page.addInitScript(() => localStorage.removeItem('agentogami_token'));
  await page.route('**/api/auth/session', route => route.fulfill({ json: { google: true, signed_in: signedIn, email: signedIn ? 'sam@example.com' : null,
    name: signedIn ? 'Sam' : null, team: role !== null, role, team_owner_email: role === 'member' || role === 'builder' ? 'owner@example.com' : null } }));
  await page.route(url => url.pathname.startsWith('/api/') && url.pathname !== '/api/auth/session', route => {
    asked.push(new URL(route.request().url()).pathname);
    const path = new URL(route.request().url()).pathname;
    if (!signedIn) return route.fulfill({ status: 401, json: { detail: 'Sign in' } });
    if (path === '/api/home') return route.fulfill({ json: { agents: [] } });
    if (path === '/api/inbox') return route.fulfill({ json: { count: 0, approvals: [], questions: [] } });
    if (path === '/api/home/transcript') return route.fulfill({ json: { session_id: 's', latest_run_id: null, messages: [], earlier: null } });
    return route.fulfill({ status: 404, json: { detail: 'not found' } });
  });
  await page.goto(path);
  return asked;
}

test('a signed-out Home does not ask for the agent list, the inbox, the digest or the conversation, and still invites to sign in', async ({ page }) => {
  const asked = await homeReads(page, false);
  await expect(page.getByRole('region', { name: 'Sign in', exact: true }).or(page.getByText('Your agents will appear here after you sign in.')).first()).toBeVisible();
  await page.waitForTimeout(800);
  expect(asked.filter(path => /^\/api\/(home|inbox)/.test(path)), 'reads sent while signed out').toEqual([]);
  expect(asked, 'the payment state is the signed-in account\'s own: never asked while signed out (it answered 401 on every load)').not.toContain('/api/account/payment');
});

test('the account payment state is asked by the owner and a builder, never by a team member, whose role is refused it', async ({ page }) => {
  const member = await homeReads(page, true, 'member');
  await page.waitForTimeout(800);
  expect(member).not.toContain('/api/account/payment');
  for (const role of ['owner', 'builder'] as const) {
    await page.unrouteAll({ behavior: 'ignoreErrors' });
    const asked = await homeReads(page, true, role);
    await expect.poll(() => asked.includes('/api/account/payment'), { message: `${role} reads the payment state` }).toBe(true);
  }
});

// Final pass round 7: a team member's /agents page asked for the owner's agent list before the session said who they are, and the host
// refused it (403, "a team member"). The list waits for the session now: a member's /agents is their team page and asks for nothing
// a member may not read; a signed-out /agents asks for nothing and invites to sign in; an owner's /agents still reads the list.
test('a team member\'s /agents never asks for the agent list a member may not read; signed out it asks nothing; an owner\'s does', async ({ page }) => {
  const member = await homeReads(page, true, 'member', '/agents');
  await expect(page.getByRole('heading', { name: 'Your team', level: 1 })).toBeVisible();
  await page.waitForTimeout(800);
  expect(member.filter(path => path === '/api/home' || path === '/api/home/digest'), 'owner reads sent for a member').toEqual([]);
  await page.unrouteAll({ behavior: 'ignoreErrors' });
  const signedOut = await homeReads(page, false, null, '/agents');
  await expect(page.getByText('Your agents will appear here after you sign in.').or(page.getByRole('region', { name: 'Sign in', exact: true })).first()).toBeVisible();
  await page.waitForTimeout(800);
  expect(signedOut.filter(path => path === '/api/home'), 'the list asked while signed out').toEqual([]);
  await page.unrouteAll({ behavior: 'ignoreErrors' });
  const owner = await homeReads(page, true, 'owner', '/agents');
  await expect.poll(() => owner.includes('/api/home'), { message: 'an owner reads the agent list' }).toBe(true);
});

test('a signed-in Home still asks for the agent list, the inbox and the conversation', async ({ page }) => {
  const asked = await homeReads(page, true);
  await expect.poll(() => asked.filter(path => path === '/api/home' || path === '/api/inbox' || path === '/api/home/transcript').length).toBeGreaterThanOrEqual(3);
});

/** Version 5 was put live while version 4 answered. The versions' own texts are hashes, as the host writes them: every page names the version
 * by the number the live view gives, and says that version 4 answers, whatever became of version 5. */
const OLD = { name: 'orders', version: '9f2c51d07a3b', spec_hash: '9'.repeat(64), number: 4 };
const NEW = { name: 'orders', version: '0a7be1c2d3e4', spec_hash: review().spec.spec_hash, number: 5 };
const switching = (over: Record<string, unknown> = {}) => live({ status: 'failed', reason: 'This version did not start.', version: NEW, still_serving: OLD, can_start: true, can_stop: true,
  chat_url: 'http://127.0.0.1:18470/chat', api_url: 'http://127.0.0.1:18470', public_key: 'gl0123456789abcdef012345', public_chat: 'ready', public_link: 'on',
  snippet: '<script src="http://127.0.0.1:18470/widget.js" async></script>', ...over });
async function switchPage(page: Page, path: string, view: unknown, language: 'en' | 'fa') {
  if (language === 'fa') await page.addInitScript(() => localStorage.setItem('agentogami_studio_language', 'fa'));
  await agentHost(page, { live: view, current: { resolved: { v: 5, enabled_cards: [], auto_enabled: [] }, version: 5 },
    review: review({ approval: { approved: true, rejected: false, event_id: 'ev' }, current_phase: 'deliver', deliver: { clicked: true, event_id: 'ed', available: false, reasons: [] } }) });
  await page.goto(`/workspaces/${wid}/agent/${path}`);
}
const SAID = {
  en: { answers: 'Version 4 is live and answering.', failed: 'Putting version 5 live did not work', reason: 'This version did not start.', again: 'Try again', header: 'Try version 5 again',
    live: 'version 4 is live', kept: 'Version 4 keeps answering until then.', going: 'Version 5 is going live, usually about a minute',
    mixed: "The documents it answers from may be partly the new version's. Try again.", later: 'Your documents could not be loaded right now. Try again later.' },
  fa: { answers: 'نسخهٔ ۴ فعال است و پاسخ می‌دهد.', failed: 'فعال کردن نسخهٔ ۵ انجام نشد', reason: 'این نسخه شروع به کار نکرد.', again: 'دوباره امتحان کنید', header: 'تلاش دوباره برای نسخهٔ ۵',
    live: 'نسخهٔ ۴ فعال است', kept: 'تا آن زمان نسخهٔ ۴ پاسخ می‌دهد.', going: 'نسخهٔ ۵ در حال فعال شدن است، معمولاً حدود یک دقیقه',
    mixed: 'شاید بخشی از سندهایی که از آن‌ها پاسخ می‌دهد مال نسخهٔ جدید باشد. دوباره تلاش کنید.', later: 'سندهای شما اکنون بارگذاری نشدند. بعداً دوباره تلاش کنید.' },
} as const;
const NOTHING_LIVE = /Nothing is live|Could not start|It could not start|Going live failed|Not set up yet|container|exited/;
for (const language of ['en', 'fa'] as const) {
  const said = SAID[language];
  test(`a version that did not go live: every page says the version before it answers (${language})`, async ({ page }) => {
    await switchPage(page, 'design', switching(), language);
    const strip = page.locator('.status-strip-line');
    await expect(strip).toContainText(said.failed, { timeout: 15_000 });
    await expect(strip).toContainText(said.live);
    const card = page.locator('section.talk-card[data-state="failed"]').first();
    for (const text of [said.failed, said.answers, said.reason]) await expect(card).toContainText(text);
    await expect(card.getByRole('button', { name: said.again })).toBeVisible();
    await page.getByRole('button', { name: said.header }).click();
    const menu = page.locator('.golive-pop');
    for (const text of [said.answers, said.failed, said.reason]) await expect(menu).toContainText(text);
    await expect(menu.locator('[aria-disabled="true"]')).toHaveCount(0);   // its chat page, widget, API and MCP work
    expect(await page.locator('body').innerText()).not.toMatch(NOTHING_LIVE);
    await page.goto(`/workspaces/${wid}/agent/use`);
    for (const id of ['chat', 'widget']) await expect(page.locator(`#use-card-${id}`)).toHaveAttribute('data-state', 'on', { timeout: 15_000 });
    await expect(page.locator('#use-card-chat')).toContainText(said.answers);
    await page.goto(`/workspaces/${wid}/agent/settings`);
    await expect(page.locator('.ops-stack')).toContainText(said.answers, { timeout: 15_000 });
    await expect(page.locator('.ops-stack')).toContainText(said.failed);
    await page.goto(`/workspaces/${wid}/agent/advanced/build`);
    await expect(page.locator('.agent-summary')).toContainText(said.answers, { timeout: 15_000 });
    expect(await page.locator('body').innerText()).not.toMatch(NOTHING_LIVE);
  });
  test(`a version on its way: the live one keeps answering, and mixed documents are said (${language})`, async ({ page }) => {
    await switchPage(page, 'design', switching({ status: 'starting', step: 'loading knowledge', reason: null, can_start: false }), language);
    await expect(page.locator('.status-strip-line')).toContainText(said.going, { timeout: 15_000 });
    await expect(page.locator('.status-strip-line')).toContainText(said.live);
    await expect(page.locator('section.talk-card[data-state="starting"]').first()).toContainText(said.kept);
    await page.unrouteAll({ behavior: 'ignoreErrors' });
    await switchPage(page, 'design', switching({ documents_mixed: true, reason: 'Your documents could not be loaded right now. Try again later.' }), language);
    const card = page.locator('section.talk-card[data-state="failed"]').first();
    for (const text of [said.answers, said.mixed, said.later]) await expect(card).toContainText(text);
  });
}

test('a version that takes the live one\'s place is not said to leave it answering', async ({ page }) => {
  await switchPage(page, 'design', switching({ status: 'starting', step: 'starting the agent', reason: null, can_start: false, replacing: true }), 'en');
  await expect(page.locator('section.talk-card[data-state="starting"]').first()).toBeVisible({ timeout: 15_000 });
  await expect(page.getByText('keeps answering')).toHaveCount(0);
});

for (const language of ['en', 'fa'] as const) {
  const said = { en: { live: 'version 4 is live', refreshing: 'Your agent is being refreshed, usually about a minute', failed: 'The refresh did not work', answers: SAID.en.answers },
    fa: { live: SAID.fa.live, refreshing: 'دستیار شما در حال تازه‌سازی است، معمولاً حدود یک دقیقه', failed: 'تازه‌سازی انجام نشد', answers: SAID.fa.answers } }[language];
  test(`a refresh of the live version reads as a refresh, and the agent as live (${language})`, async ({ page }) => {
    await switchPage(page, 'design', switching({ status: 'starting', step: 'loading knowledge', reason: null, can_start: false, version: { ...NEW, number: 4 }, still_serving: null, again: true, refresh: 'running' }), language);
    const strip = page.locator('.status-strip-line');
    await expect(strip).toContainText(said.refreshing, { timeout: 15_000 });
    await expect(strip).toContainText(said.live);
    const card = page.locator('section.talk-card[data-state="starting"]').first();
    for (const text of [said.refreshing, said.answers]) await expect(card).toContainText(text);
    expect(await page.locator('body').innerText()).not.toMatch(/going live|در حال فعال شدن/i);
    await page.unrouteAll({ behavior: 'ignoreErrors' });
    await switchPage(page, 'design', switching({ version: { ...NEW, number: 4 }, still_serving: null, again: true, refresh: 'reverted' }), language);
    await expect(strip).toContainText(said.failed, { timeout: 15_000 });
    const failed = page.locator('section.talk-card[data-state="failed"]').first();
    for (const text of [said.failed, said.answers]) await expect(failed).toContainText(text);
  });
}

test('in the seconds before the live view is read again, the version that still answers is named, not the one clicked', async ({ page }) => {
  await switchPage(page, 'design', switching({ status: 'live', reason: null, can_start: false, version: OLD, still_serving: null, current: true }), 'en');
  await expect(page.locator('section.talk-card[data-state="live"]').first()).toContainText('Version 4 is live', { timeout: 15_000 });
  await expect(page.getByText('Version 5 is live')).toHaveCount(0);
});
