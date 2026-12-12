import { expect, test, type Page } from '@playwright/test';
import { overviewFixture, spendToday } from './admin-overview-fixtures';
import { routingFixture } from './admin-routing-fixtures';

//  (admin panel v1, Studio side): People, Models and the Overview. The host is mocked at the network with the contract the server
// builder works to (error bodies are {detail, code}; a non-operator is told 404 everywhere). Nothing here needs a real host.
const unavailable = { state: 'unavailable', data: null, reason: 'not projected' };
const tenants = { tenants: [{ tenant_id: 'tenant-private-id', runs: [], operations: [], approvals: [], pending_approvals: 0,
  expired_pending_approvals: 0, budget_scopes: [], ledger: unavailable, residency: unavailable, admission: unavailable, workspaces: unavailable }] };

type Person = {
  id: string; shadowed: boolean;
  email: string; name: string | null; account: string; plan: 'trial' | 'paid'; admin: boolean; source: 'deployment' | 'panel';
  invited_by: string | null; invited_at: string | null; today_spent_usd: number | null; day_cap_usd: number | null;
};
const person = (over: Partial<Person> & { email: string }): Person => ({ id: `id-${over.email.split('@')[0].toLowerCase()}`, shadowed: false, name: null, account: `acct-${over.email.split('@')[0]}`, plan: 'trial', admin: false,
  source: 'panel', invited_by: 'owner@example.com', invited_at: '2026-10-28T09:00:00Z', today_spent_usd: 0, day_cap_usd: 2, ...over });
const startingPeople = (): Person[] => [
  person({ email: 'owner@example.com', name: 'Owner Person', plan: 'paid', admin: true, source: 'deployment', invited_by: null, invited_at: null, today_spent_usd: 0.42, day_cap_usd: 50 }),
  person({ email: 'tester@example.com', source: 'deployment', invited_by: null, invited_at: null, today_spent_usd: null, day_cap_usd: null }),
  person({ email: 'guest@example.com', name: 'Guest Person', today_spent_usd: 0.42, day_cap_usd: 2 }),
];
const models = { source: 'deploy file', models: [
  { role: 'brain', provider: 'anthropic', model: 'claude-opus-fixture', input_usd_per_mtok: 3, output_usd_per_mtok: 15, cache_read_usd_per_mtok: 0.3, cache_write_usd_per_mtok: 3.75, window: 200000, max_output: 64000 },
  // the role's fallback chain follows its row (the brain's since the owner's order of 2026-11-18), each with its own row's fields
  { role: 'brain', fallback: 1, provider: 'openai', model: 'gpt-backup-fixture', input_usd_per_mtok: 2, output_usd_per_mtok: 12, cache_read_usd_per_mtok: 0.2, cache_write_usd_per_mtok: 2.5, window: 922000, max_output: 128000 },
  { role: 'judge', provider: 'openrouter', model: 'cheap-fixture', input_usd_per_mtok: 0.075, output_usd_per_mtok: 0.3, cache_read_usd_per_mtok: null, cache_write_usd_per_mtok: null, window: 128000, max_output: null },
] };
const system = { version: '1.4.2', contracts_version: '7.0.0', healthy: true, google_signin: true, web_search: false, knowledge_embeddings: true };

type Failure = { status: number; code: string };
type Host = {
  people: Person[]; invitesEnabled: boolean; me: string | null; failNext: Failure | null; reads: number;
  /** While set, a list read waits for it: shows what the page draws before the refetch lands. */
  hold: Promise<void> | null;
  calls: { method: string; path: string; body: unknown }[]; system: typeof system | 'broken'; models: typeof models | 'broken';
};
async function host(page: Page, over: Partial<Host> = {}): Promise<Host> {
  const state: Host = { people: startingPeople(), invitesEnabled: true, me: 'owner@example.com', failNext: null, reads: 0, hold: null, calls: [], system, models, ...over };
  await page.route('**/v1/**', route => route.fulfill({ json: { pending: [], agents: [], workspaces: [], choices: [], tools: [], secrets: [], diffs: [] } }));
  await page.route(/\/api\//, async route => {
    const request = route.request();
    const url = new URL(request.url());
    const path = url.pathname;
    if (!path.startsWith('/api/')) return route.continue();   // the regex also matches /src/api/*.ts
    const method = request.method();
    if (path === '/api/auth/session') return route.fulfill({ json: { google: true, signed_in: state.me !== null, email: state.me, name: state.me ? 'Owner Person' : null } });
    if (path === '/api/admin/tenants') return route.fulfill({ json: tenants });
    if (path === '/api/home') return route.fulfill({ json: { agents: [] } });
    if (path === '/api/inbox') return route.fulfill({ json: { approvals: [], questions: [], count: 0 } });
    if (path === '/api/admin/keys') return route.fulfill({ json: { store: 'on', store_setting: 'AGENTOGAMI_PROVIDER_KEYS', first_run: false,
      tenants_own_keys: { accounts: 0, by_provider: {} }, changes: [], keys: [] } });
    if (path === '/api/admin/routing') return route.fulfill({ json: routingFixture() });
    if (path === '/api/admin/models') return state.models === 'broken' ? route.fulfill({ status: 500, json: { detail: 'broken', code: 'broken' } }) : route.fulfill({ json: state.models });
    if (path === '/api/admin/spend-today') return route.fulfill({ json: spendToday('normal') });
    if (path === '/api/admin/overview') {
      if (state.system === 'broken') return route.fulfill({ status: 500, json: { detail: 'broken', code: 'broken' } });
      const days = url.searchParams.get('days') === '30' ? 30 : 7;
      const { version, contracts_version, healthy, google_signin, web_search, knowledge_embeddings } = state.system;
      return route.fulfill({ json: { ...overviewFixture(days), now: { ...overviewFixture(days).now, version, contracts_version, healthy, google_signin, web_search, knowledge_embeddings } } });
    }
    if (path === '/api/admin/system') return state.system === 'broken' ? route.fulfill({ status: 500, json: { detail: 'broken', code: 'broken' } }) : route.fulfill({ json: state.system });
    if (path === '/api/admin/budget-caps') return route.fulfill({ status: 404, json: { detail: 'Not Found' } });
    if (path === '/api/admin/people' && method === 'GET') { state.reads++; await state.hold; return route.fulfill({ json: { invites_enabled: state.invitesEnabled, people: state.people } }); }
    if (path.startsWith('/api/admin/people')) {
      const body = request.postDataJSON() as Record<string, unknown> | null;
      state.calls.push({ method, path, body });
      if (state.failNext) { const { status, code } = state.failNext; state.failNext = null; return route.fulfill({ status, json: { detail: `plain sentence for ${code}`, code } }); }
      if (method === 'POST') {
        const added = person({ email: String(body!.email), plan: body!.plan as Person['plan'], admin: Boolean(body!.admin), today_spent_usd: 0, day_cap_usd: 2 });
        state.people = [...state.people, added];
        return route.fulfill({ status: 201, json: added });
      }
      const id = decodeURIComponent(path.split('/').pop()!);
      // The host's shape: a hidden invite has the SAME id as the deployment person that hides it. PATCH addresses the live person;
      // DELETE removes only the hidden invite when there is one (the deployment person is never removed from here).
      if (method === 'PATCH') {
        // A plan belongs to the account, so every person on that account changes with it (the admin flag is per person).
        const target = state.people.find(item => item.id === id && !item.shadowed);
        const { plan, admin } = body as Partial<Person>;
        state.people = state.people.map(item => item === target ? { ...item, ...(admin === undefined ? {} : { admin }), ...(plan ? { plan } : {}) }
          : plan && !item.shadowed && item.account === target?.account ? { ...item, plan } : item);
        return route.fulfill({ json: state.people.find(item => item.id === id && !item.shadowed) });
      }
      if (method === 'DELETE') {
        const victim = state.people.find(item => item.id === id && item.shadowed) ?? state.people.find(item => item.id === id);
        state.people = state.people.filter(item => item !== victim);
        return route.fulfill({ status: 204, body: '' });
      }
    }
    return route.fulfill({ status: 404, json: { detail: 'Not Found' } });
  });
  return state;
}
const row = (page: Page, email: string) => page.getByRole('row').filter({ hasText: email });

test('ADMIN-UI People lists both sources: deployment people are marked, spend is shown against the day cap, a missing figure is a dash', async ({ page }) => {
  await host(page);
  await page.goto('/admin/overview');
  await page.getByRole('navigation', { name: 'Operator sections' }).getByRole('link', { name: 'People', exact: true }).click();
  await expect(page).toHaveURL(/\/admin\/people$/);
  await expect(page.getByRole('heading', { name: 'People', level: 1 })).toBeVisible();
  const table = page.getByRole('table', { name: 'People who can sign in' });
  await expect(table.getByRole('row')).toHaveCount(4);   // header + three people
  await expect(table.getByText('Set by the deployment', { exact: true })).toHaveCount(2);
  await expect(row(page, 'guest@example.com')).not.toContainText('Set by the deployment');
  await expect(row(page, 'owner@example.com')).toContainText('$0.42 of $50.00');
  await expect(row(page, 'guest@example.com')).toContainText('$0.42 of $2.00');
  await expect(row(page, 'tester@example.com').getByLabel('No spend figure')).toHaveText('—');
  await expect(page.getByLabel('Plan for owner@example.com')).toHaveValue('paid');
  await expect(page.getByLabel('Plan for guest@example.com')).toHaveValue('trial');
  await expect(page.getByLabel('Admin: owner@example.com')).toBeChecked();
  await expect(page.getByLabel('Admin: guest@example.com')).not.toBeChecked();
  await page.reload();
  await expect(table.getByRole('row')).toHaveCount(4);
});

test('ADMIN-UI an invite sends email, plan and admin, shows the new row and says so', async ({ page }) => {
  const state = await host(page);
  await page.goto('/admin/people');
  const form = page.getByRole('region', { name: 'Invite person' });
  await expect(form.getByRole('button', { name: 'Invite person' })).toBeDisabled();   // nothing typed yet
  await form.getByLabel('Email', { exact: true }).fill('  new.person@example.com ');
  await form.getByLabel('Plan', { exact: true }).selectOption('paid');
  await form.getByLabel('Make this person an admin').check();
  await form.getByRole('button', { name: 'Invite person' }).click();
  await expect(row(page, 'new.person@example.com')).toBeVisible();
  await expect(page.getByLabel('Plan for new.person@example.com')).toHaveValue('paid');
  await expect(page.getByLabel('Admin: new.person@example.com')).toBeChecked();
  await expect(page.getByRole('status').filter({ hasText: 'new.person@example.com can now sign in with Google.' })).toBeVisible();
  expect(state.calls).toEqual([{ method: 'POST', path: '/api/admin/people', body: { email: 'new.person@example.com', plan: 'paid', admin: true } }]);
  await expect(form.getByLabel('Email', { exact: true })).toHaveValue('');   // ready for the next one
});

const inviteErrors: [Failure, string][] = [
  [{ status: 409, code: 'exists' }, 'That person is already on the list.'],
  [{ status: 409, code: 'invites_off' }, 'Inviting is off. The deployment has to set invite_grant first.'],
  [{ status: 422, code: 'invalid' }, 'Enter a full email address, like name@example.com.'],
];
for (const [failure, message] of inviteErrors) {
  test(`ADMIN-UI invite error ${failure.code} shows its own plain message and keeps what was typed`, async ({ page }) => {
    const state = await host(page, { failNext: failure });
    await page.goto('/admin/people');
    const form = page.getByRole('region', { name: 'Invite person' });
    await form.getByLabel('Email', { exact: true }).fill('someone@example.com');
    await form.getByRole('button', { name: 'Invite person' }).click();
    await expect(form.getByRole('alert')).toHaveText(message);
    await expect(form.getByLabel('Email', { exact: true })).toHaveValue('someone@example.com');
    await expect(form.getByLabel('Email', { exact: true })).toHaveAttribute('aria-invalid', 'true');
    expect(state.calls).toHaveLength(1);
    await expect(row(page, 'someone@example.com')).toHaveCount(0);
    expect(await page.locator('body').innerText()).not.toContain('plain sentence for');   // the code picks our wording, not the host's English
  });
}

const changeErrors: [Failure, string, boolean][] = [
  [{ status: 409, code: 'set_by_deployment' }, 'That is set by the deployment file. Change it there.', true],
  [{ status: 409, code: 'self' }, 'You cannot do that to your own entry.', true],
  [{ status: 409, code: 'stale' }, 'Someone else changed this at the same time. The list was reloaded; try again.', true],
  [{ status: 404, code: 'not_found' }, 'That person is no longer on the list. The list was reloaded.', true],
  [{ status: 500, code: 'boom' }, 'That change could not be saved. Try again.', false],
];
for (const [failure, message, reloads] of changeErrors) {
  test(`ADMIN-UI change error ${failure.code} shows its own plain message${reloads ? ' and reloads the list' : ''}`, async ({ page }) => {
    const state = await host(page);
    await page.goto('/admin/people');
    await expect(row(page, 'guest@example.com')).toBeVisible();
    const before = state.reads;
    state.failNext = failure;
    await page.getByLabel('Plan for guest@example.com').selectOption('paid');
    await expect(page.getByRole('alert')).toHaveText(message);
    expect(state.calls).toEqual([{ method: 'PATCH', path: '/api/admin/people/id-guest', body: { plan: 'paid' } }]);
    if (reloads) await expect.poll(() => state.reads).toBeGreaterThan(before); else expect(state.reads).toBe(before);
    await expect(page.getByLabel('Plan for guest@example.com')).toHaveValue('trial');   // the refused change is not shown as saved
  });
}

test('ADMIN-UI a removal the host refuses names its reason too', async ({ page }) => {
  const state = await host(page);
  await page.goto('/admin/people');
  state.failNext = { status: 409, code: 'set_by_deployment' };
  await page.getByRole('button', { name: 'Remove guest@example.com' }).click();
  await page.getByRole('button', { name: 'Remove person' }).click();
  await expect(page.getByRole('alert')).toHaveText('That is set by the deployment file. Change it there.');
  await expect(row(page, 'guest@example.com').getByRole('button', { name: 'Remove guest@example.com' })).toBeVisible();   // the confirm step closed
});

test('ADMIN-UI a deployment person cannot be made admin or removed (with the reason shown), but the plan is editable', async ({ page }) => {
  const state = await host(page);
  await page.goto('/admin/people');
  const tester = row(page, 'tester@example.com');
  const adminBox = tester.getByLabel('Admin: tester@example.com');
  const remove = tester.getByRole('button', { name: 'Remove tester@example.com' });
  await expect(adminBox).toBeDisabled();
  await expect(remove).toBeDisabled();
  await expect(tester.getByText('Admin and removal are set in the deployment file.')).toBeVisible();
  await expect(adminBox).toHaveAccessibleDescription('Admin and removal are set in the deployment file.');
  await expect(remove).toHaveAccessibleDescription('Admin and removal are set in the deployment file.');
  const guest = row(page, 'guest@example.com');
  await expect(guest.getByLabel('Admin: guest@example.com')).toBeEnabled();   // a panel person has no such limit
  await expect(guest.getByRole('button', { name: 'Remove guest@example.com' })).toBeEnabled();
  await expect(guest.getByText('Admin and removal are set in the deployment file.')).toHaveCount(0);
  await tester.getByLabel('Plan for tester@example.com').selectOption('paid');
  await expect(page.getByRole('status').filter({ hasText: 'tester@example.com was updated.' })).toBeVisible();
  await expect(page.getByLabel('Plan for tester@example.com')).toHaveValue('paid');
  expect(state.calls).toEqual([{ method: 'PATCH', path: '/api/admin/people/id-tester', body: { plan: 'paid' } }]);
});

test('ADMIN-UI two people on one account: a plan change on one shows on both rows', async ({ page }) => {
  const state = await host(page, { people: [...startingPeople(), person({ email: 'twin-a@example.com', account: 'acct-shared' }), person({ email: 'twin-b@example.com', account: 'acct-shared' })] });
  await page.goto('/admin/people');
  await expect(page.getByLabel('Plan for twin-b@example.com')).toHaveValue('trial');
  await page.getByLabel('Plan for twin-a@example.com').selectOption('paid');
  await expect(page.getByLabel('Plan for twin-a@example.com')).toHaveValue('paid');
  await expect(page.getByLabel('Plan for twin-b@example.com')).toHaveValue('paid');   // the same account: the list is read again
  await expect(page.getByLabel('Plan for guest@example.com')).toHaveValue('trial');   // another account is untouched
  expect(state.calls).toEqual([{ method: 'PATCH', path: '/api/admin/people/id-twin-a', body: { plan: 'paid' } }]);
});

test('ADMIN-UI a panel invite hidden by a deployment entry is its own row: marked, only Remove works, with the reason', async ({ page }) => {
  const state = await host(page, { people: [...startingPeople(), person({ email: 'tester@example.com', id: 'id-tester', shadowed: true })] });
  await page.goto('/admin/people');
  const table = page.getByRole('table', { name: 'People who can sign in' });
  await expect(table.getByRole('row')).toHaveCount(5);   // header + four: the hidden invite is not merged into the deployment row
  const hidden = table.getByRole('row').filter({ hasText: 'Hidden by the deployment file' });
  await expect(hidden).toHaveCount(1);
  await expect(hidden).toContainText('tester@example.com');
  await expect(hidden.getByLabel('Plan for tester@example.com')).toBeDisabled();
  await expect(hidden.getByLabel('Admin: tester@example.com')).toBeDisabled();
  await expect(hidden.getByText('so only removing this invite is possible', { exact: false })).toBeVisible();
  await expect(hidden.getByLabel('Admin: tester@example.com')).toHaveAccessibleDescription(/only removing this invite/);
  const remove = hidden.getByRole('button', { name: 'Remove tester@example.com' });
  await expect(remove).toBeEnabled();
  await remove.click();
  await hidden.getByRole('button', { name: 'Remove person' }).click();
  await expect(table.getByRole('row')).toHaveCount(4);
  await expect(page.getByText('Hidden by the deployment file')).toHaveCount(0);
  await expect(table.getByText('Set by the deployment', { exact: true })).toHaveCount(2);   // the deployment rows stay
  expect(state.calls).toEqual([{ method: 'DELETE', path: '/api/admin/people/id-tester', body: null }]);
});

// Ratchet (admin round-2 review): the host gives a hidden invite the SAME id as the deployment person that hides it, and differs only in
// shadowed:true and source:'panel'. Rows keyed, described and updated by id alone got duplicate React keys, a wrong aria-describedby, and
// a removal that took the deployment row off the page too.
test('ADMIN-UI two rows with the same id (a hidden invite and its deployment person) stay two rows: own keys, own reasons, own changes', async ({ page }) => {
  const problems: string[] = [];
  //  (B7): a host with billing off answers the one billing probe (GET /api/billing/plans) with 404, which the browser logs; it is the only expected one.
  page.on('console', message => { if (['error', 'warning'].includes(message.type()) && !/React Router Future Flag/.test(message.text()) && !message.location().url.includes('/api/billing/')) problems.push(`${message.type()}: ${message.text()}`); });
  page.on('pageerror', error => problems.push(`pageerror: ${error.message}`));
  const state = await host(page, { people: [...startingPeople(), person({ email: 'tester@example.com', id: 'id-tester', shadowed: true, source: 'panel' })] });
  await page.goto('/admin/people');
  const table = page.getByRole('table', { name: 'People who can sign in' });
  await expect(table.getByRole('row')).toHaveCount(5);
  const hidden = table.getByRole('row').filter({ hasText: 'Hidden by the deployment file' });
  const live = table.getByRole('row').filter({ hasText: 'tester@example.com' }).filter({ hasNotText: 'Hidden by the deployment file' });
  await expect(hidden).toHaveCount(1);
  await expect(live).toHaveCount(1);
  // Each row's reason text belongs to its own row (no shared id).
  await expect(live.getByLabel('Admin: tester@example.com')).toHaveAccessibleDescription('Admin and removal are set in the deployment file.');
  await expect(hidden.getByLabel('Admin: tester@example.com')).toHaveAccessibleDescription(/only removing this invite is possible/);
  await expect(hidden.getByLabel('Plan for tester@example.com')).toHaveAccessibleDescription(/only removing this invite is possible/);
  expect(await page.locator('[id^="people-reason-"]').evaluateAll(nodes => new Set(nodes.map(node => node.id)).size === nodes.length), 'reason ids are unique').toBe(true);
  // A plan change on the deployment person leaves the hidden row as it was.
  await live.getByLabel('Plan for tester@example.com').selectOption('paid');
  await expect(live.getByLabel('Plan for tester@example.com')).toHaveValue('paid');
  await expect(hidden.getByLabel('Plan for tester@example.com')).toHaveValue('trial');
  // Remove on the hidden invite drops only that row, at once (the list read that follows is held back, so this is what the page drew itself).
  let release!: () => void;
  state.hold = new Promise<void>(resolve => { release = resolve; });
  await hidden.getByRole('button', { name: 'Remove tester@example.com' }).click();
  await hidden.getByRole('button', { name: 'Remove person' }).click();
  await expect(page.getByText('Hidden by the deployment file')).toHaveCount(0);
  await expect(table.getByRole('row')).toHaveCount(4);
  await expect(live).toBeVisible();
  release(); state.hold = null;
  await expect(live.getByLabel('Plan for tester@example.com')).toHaveValue('paid');
  expect(state.calls.map(call => `${call.method} ${call.path}`)).toEqual(['PATCH /api/admin/people/id-tester', 'DELETE /api/admin/people/id-tester']);
  await page.waitForTimeout(300);   // the refetch after each call has landed: the live row is still there
  await expect(table.getByRole('row')).toHaveCount(4);
  expect(problems, 'no duplicate-key warning or console error').toEqual([]);
});

test('ADMIN-UI a file admin can remove their OWN hidden invite, while their live row stays locked', async ({ page }) => {
  const state = await host(page, { people: [...startingPeople(), person({ email: 'owner@example.com', id: 'id-owner', shadowed: true, source: 'panel' })] });   // signed in as owner@example.com
  await page.goto('/admin/people');
  const table = page.getByRole('table', { name: 'People who can sign in' });
  const hidden = table.getByRole('row').filter({ hasText: 'Hidden by the deployment file' });
  const live = table.getByRole('row').filter({ hasText: 'owner@example.com' }).filter({ hasNotText: 'Hidden by the deployment file' });
  await expect(live.getByRole('button', { name: 'Remove owner@example.com' })).toBeDisabled();
  await expect(hidden.getByRole('button', { name: 'Remove owner@example.com' })).toBeEnabled();
  await expect(hidden.getByLabel('Admin: owner@example.com')).toBeDisabled();   // only Remove is allowed on a hidden row
  await hidden.getByRole('button', { name: 'Remove owner@example.com' }).click();
  await hidden.getByRole('button', { name: 'Remove person' }).click();
  await expect(page.getByText('Hidden by the deployment file')).toHaveCount(0);
  await expect(live).toBeVisible();
  expect(state.calls.map(call => `${call.method} ${call.path}`)).toEqual(['DELETE /api/admin/people/id-owner']);
});

test('ADMIN-UI self-protection: your own panel row cannot lose admin or be removed, and says why', async ({ page }) => {
  const state = await host(page, { me: 'boss@example.com', people: [...startingPeople(), person({ email: 'Boss@Example.com', admin: true })] });
  await page.goto('/admin/people');
  const mine = row(page, 'Boss@Example.com');   // the host may spell the address in another case: still you
  await expect(mine.getByText('You', { exact: true })).toBeVisible();
  await expect(mine.getByLabel('Admin: Boss@Example.com')).toBeDisabled();
  await expect(mine.getByRole('button', { name: 'Remove Boss@Example.com' })).toBeDisabled();
  await expect(mine.getByText('You cannot change your own admin role or remove yourself.')).toBeVisible();
  await expect(mine.getByLabel('Plan for Boss@Example.com')).toBeEnabled();   // the plan is not a self-lockout
  await expect(row(page, 'guest@example.com').getByText('You', { exact: true })).toHaveCount(0);
  expect(state.calls).toEqual([]);
});

test('ADMIN-UI removing needs a confirm step in the page; keeping changes nothing; confirming removes the row', async ({ page }) => {
  const state = await host(page);
  let nativeDialogs = 0;
  page.on('dialog', dialog => { nativeDialogs++; void dialog.dismiss(); });
  await page.goto('/admin/people');
  const guest = row(page, 'guest@example.com');
  await guest.getByRole('button', { name: 'Remove guest@example.com' }).click();
  await expect(guest.getByText('Remove Guest Person (guest@example.com)? Their sessions end at their next request.', { exact: false })).toBeVisible();
  expect(state.calls).toEqual([]);                                              // nothing is sent by the first click
  await expect(guest.getByRole('button', { name: 'Keep person' })).toBeFocused();   // the safe choice has focus
  await guest.getByRole('button', { name: 'Keep person' }).click();
  await expect(guest.getByRole('button', { name: 'Remove guest@example.com' })).toBeVisible();
  expect(state.calls).toEqual([]);
  await guest.getByRole('button', { name: 'Remove guest@example.com' }).click();
  await guest.getByRole('button', { name: 'Remove person' }).click();
  await expect(row(page, 'guest@example.com')).toHaveCount(0);
  await expect(page.getByRole('status').filter({ hasText: 'guest@example.com was removed.' })).toBeVisible();
  expect(state.calls).toEqual([{ method: 'DELETE', path: '/api/admin/people/id-guest', body: null }]);
  expect(nativeDialogs).toBe(0);   // never window.confirm
});

test('ADMIN-UI with inviting off the form is hidden and one line says how to turn it on', async ({ page }) => {
  await host(page, { invitesEnabled: false });
  await page.goto('/admin/people');
  await expect(page.getByRole('table', { name: 'People who can sign in' })).toBeVisible();
  await expect(page.getByLabel('Email', { exact: true })).toHaveCount(0);
  await expect(page.getByRole('button', { name: 'Invite person' })).toHaveCount(0);
  await expect(page.getByText('Inviting is off until the deployment sets invite_grant.', { exact: false })).toBeVisible();
});

test('ADMIN-UI the people list failing is an honest error with a retry, not an empty table', async ({ page }) => {
  await host(page);
  let fail = true;
  await page.route('**/api/admin/people', route => fail ? route.fulfill({ status: 503, json: { detail: 'down', code: 'down' } }) : route.fallback());
  await page.goto('/admin/people');
  await expect(page.getByRole('heading', { name: 'The people list is unavailable' })).toBeVisible();
  fail = false;
  await page.getByRole('button', { name: 'Try again' }).click();
  await expect(page.getByRole('table', { name: 'People who can sign in' })).toBeVisible();
});

test('ADMIN-UI Models is a read-only table of roles, prices per million tokens, window and max output; a missing number is a dash', async ({ page }) => {
  await host(page);
  await page.goto('/admin/models');
  await expect(page.getByRole('heading', { name: 'Models', level: 1 })).toBeVisible();
  await expect(page.getByText('Prices come from the deployment file; changing one needs a deploy.', { exact: false })).toBeVisible();
  await expect(page.getByText('Not available yet')).toHaveCount(0);
  const table = page.getByRole('table', { name: 'Models and prices' });
  await expect(table.getByRole('columnheader')).toHaveText(['Role', 'Model', 'Input', 'Output', 'Cache read', 'Cache write', 'Context window', 'Max output']);
  const brain = table.getByRole('row').filter({ hasText: 'claude-opus-fixture' });
  await expect(brain.getByRole('rowheader')).toHaveText('brain');
  await expect(brain.getByRole('cell')).toHaveText(['claude-opus-fixtureanthropic', '$3.00', '$15.00', '$0.30', '$3.75', '200,000', '64,000']);
  const backup = table.getByRole('row').filter({ hasText: 'gpt-backup-fixture' });
  await expect(backup.getByRole('rowheader')).toHaveText('brainBackup model 1');
  await expect(backup.getByRole('cell')).toHaveText(['gpt-backup-fixtureopenai', '$2.00', '$12.00', '$0.20', '$2.50', '922,000', '128,000']);
  const judge = table.getByRole('row').filter({ hasText: 'cheap-fixture' });
  await expect(judge.getByRole('cell')).toHaveText(['cheap-fixtureopenrouter', '$0.075', '$0.30', '—', '—', '128,000', '—']);
  await expect(page.getByRole('textbox')).toHaveCount(0);   // read-only: nothing to type into
  await expect(page.locator('.operator-content button:not(.admin-keys button):not(.admin-routing button)')).toHaveCount(0);   // no edit or save control on the prices (the keys and the routes above have their own)
});

test('ADMIN-UI Models: an empty list and a failing read each say so', async ({ page }) => {
  const state = await host(page, { models: { source: 'deploy file', models: [] } });
  await page.goto('/admin/models');
  await expect(page.getByRole('heading', { name: 'No models are configured.' })).toBeVisible();
  state.models = 'broken';
  await page.reload();
  await expect(page.getByRole('heading', { name: 'The model list is unavailable' })).toBeVisible();
});

test('ADMIN-UI the Overview Now card shows version, contracts version, health and the three On or Off lines', async ({ page }) => {
  const state = await host(page);
  await page.goto('/admin/overview');
  const card = page.getByRole('region', { name: 'Now', exact: true });
  await expect(page.getByText('System health: Not available yet')).toHaveCount(0);
  await expect(card.getByText('1.4.2', { exact: true })).toBeVisible();
  await expect(card.getByText('7.0.0', { exact: true })).toBeVisible();
  await expect(card.getByText('Healthy', { exact: true })).toBeVisible();
  await expect(card.locator('.ui-badge--success', { hasText: 'Healthy' })).toHaveCount(1);
  const line = (name: string) => card.locator('div', { has: page.getByText(name, { exact: true }) }).last();
  await expect(line('Google sign-in')).toContainText('On');
  await expect(line('Web search')).toContainText('Off');
  await expect(line('Knowledge embeddings')).toContainText('On');
  // The other way round: unhealthy is danger, not mint, and the switches follow the host.
  state.system = { ...system, healthy: false, google_signin: false, web_search: true, knowledge_embeddings: false };
  await page.reload();
  await expect(card.getByText('Unhealthy', { exact: true })).toBeVisible();
  await expect(card.locator('.ui-badge--danger')).toHaveText('Unhealthy');   // the deployer in the fixture is up, so it is the only red one
  await expect(card.locator('.ui-badge--success', { hasText: 'Healthy' })).toHaveCount(0);
  await expect(line('Google sign-in')).toContainText('Off');
  await expect(line('Web search')).toContainText('On');
  await expect(line('Knowledge embeddings')).toContainText('Off');
  // Owner, production 2026-11-04: the unfinished "Agent health: Not available yet" line is gone.
  await expect(page.getByText(/not available yet/i)).toHaveCount(0);
});

test('ADMIN-UI the Overview failing says so and can be retried', async ({ page }) => {
  const state = await host(page, { system: 'broken' });
  await page.goto('/admin/overview');
  await expect(page.getByRole('heading', { name: 'The overview is unavailable' })).toBeVisible();
  state.system = system;
  await page.getByRole('button', { name: 'Try again' }).click();
  await expect(page.getByRole('region', { name: 'Now', exact: true }).getByText('1.4.2')).toBeVisible();
});

test('ADMIN-UI Usage points to People for per-person spend instead of repeating it', async ({ page }) => {
  await host(page);
  await page.goto('/admin/usage');
  await page.getByRole('link', { name: 'Open People' }).click();
  await expect(page).toHaveURL(/\/admin\/people$/);
});

test('ADMIN-UI a non-operator has no Admin link and every admin address is the access-required page, without a single People call', async ({ page }) => {
  const state = await host(page, { me: 'plain@example.com' });
  await page.route('**/api/admin/tenants', route => route.fulfill({ status: 404, json: { detail: 'Not Found', code: 'not_found' } }));
  for (const path of ['people', 'models', 'overview']) {
    await page.goto(`/admin/${path}`);
    await expect(page.getByRole('heading', { name: 'Operator access required' })).toBeVisible();
    await expect(page.getByRole('navigation', { name: 'Operator sections' })).toHaveCount(0);
    await expect(page.getByRole('table')).toHaveCount(0);
    await page.getByRole('button', { name: 'User menu', exact: true }).click();
    await expect(page.getByRole('link', { name: 'Operator area', exact: true })).toHaveCount(0);
    await page.getByRole('button', { name: 'User menu', exact: true }).click();
  }
  expect(state.calls).toEqual([]);
  expect(state.reads).toBe(0);
});

// Both themes at both widths: nothing scrolls sideways, and the screenshots are the evidence for the squint test.
for (const theme of ['light', 'dark'] as const) {
  test(`ADMIN-UI ${theme}: People, Models and Overview fit desktop and a phone with no sideways scroll`, async ({ page }, info) => {
    await host(page);
    await page.addInitScript(() => localStorage.setItem('agentogami_theme', 'system'));   // follow the emulated scheme (dark is the default)
    await page.emulateMedia({ reducedMotion: 'reduce', colorScheme: theme });
    for (const width of [1440, 390]) {
      await page.setViewportSize({ width, height: 900 });
      for (const section of ['overview', 'people', 'models']) {
        await page.goto(`/admin/${section}`);
        await expect(page.getByRole('navigation', { name: 'Operator sections' })).toBeVisible();
        if (section === 'people') await expect(page.getByRole('table', { name: 'People who can sign in' })).toBeVisible();
        if (section === 'models') await expect(page.getByRole('table', { name: 'Models and prices' })).toBeVisible();
        if (section === 'models') await expect(page.getByText('Backup model 1', { exact: true })).toBeVisible();   // the fallback row's label, both themes
        if (section === 'overview') await expect(page.getByRole('region', { name: 'Now', exact: true }).getByText('1.4.2')).toBeVisible();
        // the section links (.operator-sidebar nav) are a row that scrolls by design, so they may reach past the edge
        const wide = await page.evaluate(() => ({ page: document.documentElement.scrollWidth - window.innerWidth,
          cut: [...document.querySelectorAll('main *')].filter(element => element.getBoundingClientRect().right > window.innerWidth + 1
            && !element.closest('.visually-hidden, .ov-sr') && !element.closest('.operator-sidebar nav') && getComputedStyle(element).position !== 'absolute').map(element => element.className || element.tagName).slice(0, 5) }));
        expect(wide.page, `${section} at ${width}px scrolls sideways`).toBeLessThanOrEqual(0);
        expect(wide.cut, `${section} at ${width}px has content past the edge`).toEqual([]);
        await page.screenshot({ path: info.outputPath(`${theme}-${width}-${section}.png`), fullPage: true });
      }
    }
  });
}

test('ADMIN-UI Persian: the new sections are Persian, right to left, and still fit a phone', async ({ page }, info) => {
  await host(page);
  await page.addInitScript(() => localStorage.setItem('agentogami_studio_language', 'fa'));
  await page.setViewportSize({ width: 390, height: 900 });
  await page.goto('/admin/people');
  await expect(page.getByRole('heading', { name: 'افراد', level: 1 })).toBeVisible();
  await expect(page.locator('html')).toHaveAttribute('dir', 'rtl');
  await expect(page.getByRole('table', { name: 'افرادی که می‌توانند وارد شوند' })).toBeVisible();
  await expect(page.getByRole('region', { name: 'دعوت از یک نفر' })).toBeVisible();
  await expect(page.getByText('تنظیم‌شده در استقرار').first()).toBeVisible();
  await expect(page.getByText('Set by the deployment')).toHaveCount(0);
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true);
  await page.screenshot({ path: info.outputPath('fa-390-people.png'), fullPage: true });
  await page.goto('/admin/models');
  await expect(page.getByRole('heading', { name: 'مدل‌ها', level: 1 })).toBeVisible();
  await expect(page.getByText('قیمت‌ها از فایل استقرار می‌آیند', { exact: false })).toBeVisible();
  // a fallback row's place in the chain, in Persian words and digits, as the console's other numbers
  await expect(page.getByRole('row').filter({ hasText: 'gpt-backup-fixture' }).getByRole('rowheader')).toHaveText('brainمدل پشتیبان ۱');
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true);
  await page.screenshot({ path: info.outputPath('fa-390-models.png'), fullPage: true });
  await page.goto('/admin/overview');
  await expect(page.getByRole('region', { name: 'همین حالا', exact: true }).getByText('سالم', { exact: true })).toBeVisible();
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true);
  await page.screenshot({ path: info.outputPath('fa-390-overview.png'), fullPage: true });
});
