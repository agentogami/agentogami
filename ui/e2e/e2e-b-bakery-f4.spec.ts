import { viewAs } from './view-as';
import { expect, test, type Page } from '@playwright/test';
import { host, wid } from './e2e-b-agent-host';
import { persian } from './e2e-b-lib';

// Bakery run 1, browser test F4 (ui-findings.md): U1 an answer pending at reload comes back, U2 a plain sentence for "vault not
// configured", U3 the bare workspace URL, U4 plain words for a client (Simple) with the facts kept in Advanced, U5 no 404 for a
// design proposal that was never written. The host is answered at the network edge, like the other e2e-b specs.

// ---- U1: the delivered chat page -------------------------------------------------------------------------------------
async function chatHost(page: Page) {
  const seen = { messages: 0, sessions: 0, answered: false };
  await page.route('**/widget/v1/**', async route => {
    const url = new URL(route.request().url());
    const method = route.request().method();
    if (url.pathname.endsWith('/config')) return route.fulfill({ json: { public_key: 'pk_bakery', title: 'Bakery helper', language: 'en', direction: 'ltr',
      signed_identity: false, max_input_chars: 2000, feedback: false } });
    if (url.pathname.endsWith('/session')) { seen.sessions++; return route.fulfill({ json: { token: 'visitor-token', expires_at: Math.floor(Date.now() / 1000) + 3600 } }); }
    if (url.pathname.endsWith('/messages') && method === 'POST') {
      // The host answers after a short while, as a real one does: "Working on it" shows long before the run id is known (Issue #127).
      await new Promise(resolve => setTimeout(resolve, 400));
      seen.messages++; return route.fulfill({ status: 202, json: { run_id: 'run-pending-1', conversation_id: 'conv-1' } }); }
    if (url.pathname.endsWith('/events')) return route.abort();   // the live preview is optional: the page reads the saved result
    if (url.pathname.endsWith('/runs/run-pending-1')) return route.fulfill({ json: seen.answered
      ? { run_id: 'run-pending-1', state: 'done', answer: 'We open at 7:00 every morning.' } : { run_id: 'run-pending-1', state: 'working', answer: '' } });
    return route.fulfill({ status: 404, json: {} });
  });
  return seen;
}

test('U1 a reload while an answer is pending brings the question back, still working, and then the answer', async ({ page }) => {
  const seen = await chatHost(page);
  await page.goto('/chat.html');
  await page.getByRole('textbox').fill('When do you open?');
  await page.getByRole('button', { name: 'Send', exact: true }).click();
  await expect(page.getByRole('status').filter({ hasText: 'Working on it' })).toBeVisible();
  // "Working on it" shows from the click, before the host has answered the message: a reload then has no run to bring back (the
  // question is kept only once the host gave the run's id). The reload this test means comes after that, so wait for the saved run.
  await expect(page.getByRole('log')).toContainText('When do you open?');
  await page.waitForFunction(() => (sessionStorage.getItem('agentogami_chat_log:pk_bakery:anon') ?? '').includes('run-pending-1'));
  await page.reload();
  // After the reload: the question is still there, the page says it is working, and nothing was sent a second time.
  await expect(page.getByRole('log')).toContainText('When do you open?');
  await expect(page.getByRole('status').filter({ hasText: 'Working on it' })).toBeVisible();
  // while the answer is pending the page offers Stop in place of Send (it used to show a disabled "Sending").
  await expect(page.getByRole('button', { name: 'Stop' })).toBeEnabled();
  await expect(page.getByRole('button', { name: 'Send', exact: true })).toHaveCount(0);
  seen.answered = true;
  await expect(page.getByRole('log')).toContainText('We open at 7:00 every morning.', { timeout: 10_000 });
  await expect(page.getByRole('button', { name: 'Send', exact: true })).toBeDisabled();   // empty box, idle again
  await expect(page.getByRole('status').filter({ hasText: 'Working on it' })).toHaveCount(0);
  expect(seen.messages).toBe(1);
  expect(seen.sessions).toBe(1);   // the visitor's session came back from the tab too
  // A second reload with the finished answer keeps it.
  await page.reload();
  await expect(page.getByRole('log')).toContainText('We open at 7:00 every morning.');
});

// ---- U2 --------------------------------------------------------------------------------------------------------------
test('U2 the vault refusal reads as a plain sentence; the host text sits in technical details', async ({ page }) => {
  await host(page);
  await page.route('**/api/workspaces/*/vault', route => route.fulfill({ status: 400,
    json: { detail: 'vault not configured on this host: configure its master key and restart' } }));
  await page.goto(`/workspaces/${wid}/agent/advanced/key`);   // slice 5: the credential form is Advanced › Manual key
  const alert = page.getByRole('alert').filter({ hasText: "Stored credentials aren't set up on this server yet, so ask your administrator." });
  await expect(alert).toBeVisible();
  const raw = alert.getByText('vault not configured on this host: configure its master key and restart');
  await expect(raw).toBeHidden();                       // inside a closed <details>
  await alert.getByText('Technical details').click();
  await expect(raw).toBeVisible();
});

// ---- U3 --------------------------------------------------------------------------------------------------------------
test('U3 the bare workspace URL opens the Design page, not the crash screen', async ({ page }) => {
  await host(page);
  await page.goto(`/workspaces/${wid}`);
  await expect(page).toHaveURL(new RegExp(`/workspaces/${wid}/agent/design$`));
  await expect(page.getByText('Something broke in the page')).toHaveCount(0);
  await expect(page.getByRole('region', { name: 'Agent page', exact: true })).toBeVisible();
  await page.goto(`/workspaces/${wid}/agent`);
  await expect(page).toHaveURL(new RegExp(`/workspaces/${wid}/agent/design$`));
});

// Final pass, row J05: an address Studio has no page for is a calm not-found page in the shell, never the crash screen.
for (const [who, signedIn, back, to] of [['signed in', true, 'Back to Agents', /\/agents$/], ['signed out', false, 'Back to home', /\/$/]] as const) {
  test(`U3 an unknown address (${who}): one calm sentence in the shell and "${back}", not the crash screen`, async ({ page }) => {
    await host(page);
    if (!signedIn) await page.addInitScript(() => localStorage.removeItem('agentogami_token'));   // the host fixture stores one
    await page.route('**/api/auth/session', route => route.fulfill({ json: { google: true, signed_in: signedIn, email: signedIn ? 'sam@example.com' : null, name: signedIn ? 'Sam' : null } }));
    await page.goto('/this-page-does-not-exist');
    await expect(page.getByRole('heading', { name: 'This page does not exist' })).toBeVisible();
    await expect(page.getByText('Something broke in the page')).toHaveCount(0);
    await expect(page.getByText('Not Found')).toHaveCount(0);
    await expect(page.getByRole('navigation').first()).toBeVisible();   // the shell is still there
    await expect(page.getByRole('navigation', { name: 'Breadcrumb' }), 'no made-up "Test and runs" trail on a page that does not exist').toHaveCount(0);
    await page.getByRole('link', { name: back, exact: true }).click();
    await expect(page).toHaveURL(to);
    await expect(page.getByText('This page does not exist')).toHaveCount(0);
  });
}

test('U3 an unknown address in Persian reads right to left with its own words', async ({ page }) => {
  await persian(page);
  await host(page);
  await page.route('**/api/auth/session', route => route.fulfill({ json: { google: true, signed_in: true, email: 'sam@example.com', name: 'Sam' } }));
  await page.goto('/this-page-does-not-exist');
  await expect(page.getByRole('heading', { name: 'این صفحه وجود ندارد' })).toBeVisible();
  await expect(page.getByRole('link', { name: 'بازگشت به دستیارها', exact: true })).toBeVisible();
  await expect(page.getByText('Something broke in the page')).toHaveCount(0);
  expect(await page.evaluate(() => document.documentElement.dir)).toBe('rtl');
});

// Final pass, row S1-G17: a signed-in person whose session ends while a page is open (removed from a team, a host restart) lands on the
// signed-out home with one sentence, never on a half-loaded designer with red boxes.
test('a session that ends while the designer is open goes to the signed-out home with one sentence and no error boxes', async ({ page }) => {
  await host(page);
  await page.addInitScript(() => localStorage.removeItem('agentogami_token'));   // the host fixture stores one; a Google session has none
  await page.route('**/api/auth/session', route => route.fulfill({ json: { google: true, signed_in: true, email: 'sam@example.com', name: 'Sam', role: 'builder', team: true } }));
  let gone = false;   // the session ends after the page has loaded: from then on every call answers 401
  for (const pattern of ['**/api/workspaces/**', '**/api/home**', '**/api/inbox**']) {
    await page.route(pattern, route => gone ? route.fulfill({ status: 401, json: { detail: 'not signed in' } }) : route.fallback());
  }
  await page.goto(`/workspaces/${wid}/agent/design`);
  await expect(page.getByRole('region', { name: 'Agent page', exact: true })).toBeVisible();
  gone = true;   // the open page's next read (the rail's Inbox count, the designer's polling) is refused
  await expect(page).toHaveURL(/\/$/);
  // the session was a team member's: the sentence also says that a removal from the team ends the access
  await expect(page.getByText("You were signed out. If the team's owner removed you, your access to the team's agents has ended; otherwise sign in again to continue.")).toBeVisible();
  await expect(page.getByText('Design conversation unavailable')).toHaveCount(0);
  await expect(page.getByText('The list of pages to choose from could not be loaded')).toHaveCount(0);
  await expect(page.getByRole('alert')).toHaveCount(0);
  await expect(page.getByRole('button', { name: 'Continue with Google' })).toBeVisible();
});

test('U3 the error boundary catches a render crash inside a page', async ({ page }) => {
  await host(page);
  // The host sends a home list the page cannot draw (a number where the list should be): the screen must still be the recoverable one.
  await page.route('**/api/home', route => route.fulfill({ json: { agents: [{ workspace_id: wid, name: { not: 'text' }, status: 'live', version: 1, spend: null }] } }));
  await page.goto('/');
  await expect(page.getByText('Something broke in the page')).toBeVisible();
  await expect(page.getByRole('button', { name: 'Back to Agents' })).toBeVisible();
});

// ---- U4 --------------------------------------------------------------------------------------------------------------
const liveAgent = { workspace_id: wid, name: 'Bakery helper', status: 'live', version: 2,
  spend: { settled: { amount: 335_944, currency: 'USD' }, held: { amount: 0, currency: 'USD' } } };

for (const advanced of [false, true]) {
  test(`U4 Home card (${advanced ? 'Advanced' : 'Simple'}): ${advanced ? 'the version and the spend show' : 'a client sees Live, no version and no spend'}`, async ({ page }) => {
    await host(page, { advanced });
    await page.route('**/api/home', route => route.fulfill({ json: { agents: [liveAgent] } }));
    await page.goto('/');
    const card = page.getByRole('region', { name: 'Bakery helper', exact: true });
    await expect(card).toBeVisible();
    if (advanced) {
      await expect(card.getByText('Live v2', { exact: true })).toBeVisible();
      await expect(card.getByText('$0.34 spent', { exact: true })).toBeVisible();
    } else {
      await expect(card.getByText('Live', { exact: true })).toBeVisible();
      await expect(card).not.toContainText('v2');
      await expect(card).not.toContainText('USD');
    }
  });

  test(`U4 Quality (${advanced ? 'Advanced' : 'Simple'}): ${advanced ? 'judge label and cost show' : 'plain words, no judge label, cost shows'}; reasons never carry JSON quoting`, async ({ page }) => {
    await host(page, { advanced, answer: path => path.endsWith('/quality') ? { json: { coverage: { untested_tiles: [], untested_evidence_settings: [] }, self_test: null,
      report: {
        evaluation_id: 'eval-opaque-id-9f3', phase: 'completed',
        current: { version: 2, totals: { passed: 22, failed: 1, indeterminate: 0, invalid: 0, incomplete: 0, of: 23 }, cost: { settled: 64_596, held: 0, currency: 'USD' }, active_time_s: 318, completed_at: '2026-10-18T16:53:13+00:00' },
        baseline: null, net_passes: null, totals: { passed: 22, failed: 1, indeterminate: 0, invalid: 0, incomplete: 0, of: 23 },
        by_source: {}, by_tile: {},
        failures: [{ id: 'c1', name: 'Price of the croissant?', source: 'client', tile: 'purpose', difficulty: 'easy', result: 'failed', incomplete: false, mode: 'criteria',
          before: null, why: ['"The answer begins \\"Hello\\" and continues in Persian."'], expected_kind: 'criteria', expected: ['Says 45,000 toman'], answer: 'Fifty thousand.' }],
        failures_hidden: 0, regressions: [], fixed: [], untested_tiles: [], incomplete: false, incomplete_reason: null,
        gates: { complete: true, safety: true, easy: true, overall: true, regressions: true, overall_percent: 80, accepted_exceptions: [], eligible: true },
        judge: { model: 'judge-model', calibrated: false, label: 'uncalibrated' }, accepted_risks: [], requires_version_approval: false } } } : undefined });
    await page.goto(`/workspaces/${wid}/agent/quality`);
    const card = page.getByRole('region', { name: 'Latest report card', exact: true });
    await expect(card.getByRole('heading', { name: '22 of 23 passed · 1 did not pass' })).toBeVisible();
    const failures = page.getByRole('region', { name: 'Questions that did not pass', exact: true });
    await expect(failures).toContainText('The answer begins "Hello" and continues in Persian.');   // the sentence, not \"...\" inside quotes
    await expect(failures).not.toContainText('\\"');
    if (advanced) {
      await expect(card.getByText('Uncalibrated judge', { exact: true })).toBeVisible();
      await expect(card.getByText('Cost of this run', { exact: true })).toBeVisible();
      await expect(card).toContainText('$0.06');
      await expect(failures.getByText('Purpose', { exact: true })).toBeVisible();
    } else {
      await expect(card).not.toContainText('judge');
      await expect(card.getByText('Cost of this run', { exact: true })).toBeVisible();   // owner 2026-10-20: the cost shows in both views
      await expect(card).toContainText('$0.06');
      await expect(card).toContainText('checked by an automatic reviewer');
      await expect(failures.getByText('Purpose', { exact: true })).toHaveCount(0);
    }
  });
}

// ---- U5 --------------------------------------------------------------------------------------------------------------
test('U5 the Design page asks for the optional proposal file the quiet way: no 404 in the browser', async ({ page }) => {
  await viewAs(page, 'advanced');   // the right-hand panel and the blueprint are Advanced's since slice 3
  await host(page);
  const proposal: { url: string; status: number }[] = [];
  // Like the host: `?optional=true` on a file that was never written is an empty 200; without it the file is a 404.
  await page.route(url => url.pathname.endsWith('/files/design/proposed-spec.json'), route => {
    const optional = new URL(route.request().url()).searchParams.get('optional') === 'true';
    const status = optional ? 200 : 404;
    proposal.push({ url: route.request().url(), status });
    return route.fulfill({ status, json: optional ? { path: 'design/proposed-spec.json', content: null } : { detail: 'no such file' } });
  });
  const notFound: string[] = [];
  page.on('response', response => { if (response.status() === 404 && /proposed-spec/.test(response.url())) notFound.push(response.url()); });
  await page.goto(`/workspaces/${wid}/agent/design`);
  await expect(page.getByLabel('Saved design proposal')).toContainText('No saved proposal yet');
  expect(proposal.length).toBeGreaterThan(0);
  expect(notFound).toEqual([]);
  expect(proposal.every(item => item.status === 200)).toBe(true);
});
