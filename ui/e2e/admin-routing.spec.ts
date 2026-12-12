import { expect, test, type Page } from '@playwright/test';
import { keyWarnings, routingFixture, type Chain } from './admin-routing-fixtures';

// The Models and keys page's model routing (hosts/admin_routing.py), Studio side. The host is mocked at the network with the contract
// of the routing routes (error bodies {detail, code}, a refused save's `refusals`). Journeys: change the brain's model and fallbacks in
// three clicks (a smaller fallback window is a warning, a refused save keeps the dialog open with the server's reason), test a chain,
// use an earlier version again and go back to the server file; the change shows in the Changes list; and the page reads in Persian on
// a phone. With SHOTS set (a folder), the Models section is saved as pictures, light and dark, wide and narrow, English and Persian.
const unavailable = { state: 'unavailable', data: null, reason: 'not projected' };
const tenants = { tenants: [{ tenant_id: 'tenant-private-id', runs: [], operations: [], approvals: [], pending_approvals: 0,
  expired_pending_approvals: 0, budget_scopes: [], ledger: unavailable, residency: unavailable, admission: unavailable, workspaces: unavailable }] };
const models = { source: 'deploy file', models: [
  { role: 'main', fallback: 0, provider: 'openai', model: 'gpt-fixture-large', input_usd_per_mtok: 2, output_usd_per_mtok: 10, cache_read_usd_per_mtok: 0.2,
    cache_write_usd_per_mtok: 2, window: 400000, max_output: 128000 }] };
const shots = process.env.SHOTS;

type Host = { revision: number; saved: Record<string, Chain>; refuseNext: boolean;
  calls: { method: string; path: string; body: unknown }[]; changes: Record<string, unknown>[] };

async function host(page: Page): Promise<Host> {
  const state: Host = { revision: 4, saved: { main: { model: 'openai:gpt-fixture-large', fallback: ['anthropic:claude-fixture-strong'] } },
    refuseNext: false, calls: [], changes: [{ at: '2026-12-02T10:14:00Z', actor: 'owner', action: 'key_set', target: 'openai_api_key', hint: 'k9Qz' }] };
  await page.route('**/v1/**', route => route.fulfill({ json: { pending: [], agents: [], workspaces: [], choices: [], tools: [], secrets: [], diffs: [] } }));
  await page.route(/\/api\//, async route => {
    const request = route.request();
    const path = new URL(request.url()).pathname;
    if (!path.startsWith('/api/')) return route.continue();
    const method = request.method();
    if (path === '/api/auth/session') return route.fulfill({ json: { google: true, signed_in: true, email: 'owner@example.com', name: 'Owner Person' } });
    if (path === '/api/admin/tenants') return route.fulfill({ json: tenants });
    if (path === '/api/home') return route.fulfill({ json: { agents: [] } });
    if (path === '/api/inbox') return route.fulfill({ json: { approvals: [], questions: [], count: 0 } });
    if (path === '/api/admin/system') return route.fulfill({ json: { version: '1.0.0', contracts_version: '7.0.0', healthy: true, google_signin: true,
      web_search: false, knowledge_embeddings: false, brain_skills: false, keys_missing: 0 } });
    if (path === '/api/admin/models') return route.fulfill({ json: models });
    if (path === '/api/admin/keys') return route.fulfill({ json: { store: 'on', store_setting: 'AGENTOGAMI_PROVIDER_KEYS', first_run: false,
      tenants_own_keys: { accounts: 0, by_provider: {} }, changes: state.changes, keys: [
        { ref: 'openai_api_key', providers: ['openai'], roles: ['main'], address: 'https://api.openai.com', settable: true, source: 'set_here',
          hint: 'k9Qz', set_at: '2026-12-02T10:14:00Z', set_by: 'owner', previous: null, last_used_day: '2026-12-09', live_agents: null }] } });
    if (path === '/api/admin/routing' && method === 'GET') return route.fulfill({ json: routingFixture(state.revision, state.saved) });
    if (path.startsWith('/api/admin/routing')) {
      const body = request.postDataJSON() as Record<string, unknown>;
      state.calls.push({ method, path, body });
      if (path.endsWith('/test')) return route.fulfill({ json: { role: body.role, ok: false, links: [
        { model: 'openai:gpt-fixture-large', ok: true, outcome: 'ok', status: 200, first_word_ms: 420, total_ms: 910 },
        { model: 'anthropic:claude-fixture-strong', ok: false, outcome: 'rate_limited', status: 429 },
        { model: 'spare:spare-fixture-chat', ok: false, outcome: 'missing', status: null }] } });
      if (state.refuseNext) {
        state.refuseNext = false;
        return route.fulfill({ status: 422, json: { detail: 'The models were not saved: anthropic:claude-fixture-light: max_output_tokens 32000 is over the model\'s max_output 16000.',
          code: 'refused', refusals: [{ where: 'models.main.max_output_tokens', message: 'anthropic:claude-fixture-light: max_output_tokens 32000 is over the model\'s max_output 16000' }] } });
      }
      if (path.endsWith('/restore')) {
        state.revision += 1;
        state.saved = { main: { model: 'anthropic:claude-fixture-strong', fallback: ['openai:gpt-fixture-large'] } };
        state.changes = [{ at: '2026-12-03T09:00:00Z', actor: 'owner', action: 'route_restored', target: 'routes', revision: 3, note: 'Strong first' }, ...state.changes];
        return route.fulfill({ json: routingFixture(state.revision, state.saved) });
      }
      state.revision += 1;
      state.saved = body.roles as Record<string, Chain>;
      state.changes = [{ at: '2026-12-03T09:00:00Z', actor: 'owner', action: 'route_saved', target: 'routes', revision: state.revision,
        ...(body.note ? { note: body.note } : {}) }, ...state.changes];
      return route.fulfill({ json: { ...routingFixture(state.revision, state.saved), warnings: keyWarnings(state.saved) } });
    }
    return route.fulfill({ status: 404, json: { detail: 'Not Found' } });
  });
  return state;
}

// The first visit compiles the page on the Vite dev server, which can outlast the 5 s default on a busy machine.
async function open(page: Page) {
  await page.goto('/admin/models');
  await expect(page.locator('.admin-routing table')).toBeVisible({ timeout: 20_000 });
}

const chainOf = (page: Page, role: RegExp) => page.getByRole('table', { name: 'Models of the brain\'s roles' }).getByRole('row', { name: role })
  .getByRole('list', { name: 'Model, then fallbacks in order' });

test('ADMIN-ROUTING: the operator swaps the brain\'s model and fallbacks in three clicks; a refused save says why; the change is listed', async ({ page }) => {
  await page.setViewportSize({ width: 1440, height: 1100 });
  const state = await host(page);
  await open(page);
  await expect(page.getByRole('heading', { name: 'Models', exact: true })).toBeVisible();
  await expect(page.getByText('Revision 4 · by owner')).toBeVisible();
  const table = page.getByRole('table', { name: 'Models of the brain\'s roles' });
  const brain = table.getByRole('row', { name: /Brain · strong/ });
  await expect(brain).toContainText('Set here');
  await expect(chainOf(page, /Brain/).getByRole('listitem')).toHaveText(['1. gpt-fixture-large openai', '2. claude-fixture-strong anthropic', '3. —']);
  await expect(chainOf(page, /Built agents/).getByRole('listitem')).toHaveText(['1. claude-fixture-light anthropic', '2. open-fixture-small openrouter', '3. —']);
  await expect(table.getByRole('row', { name: /Built agents/ })).toContainText('Applies to agents built from now on');
  await expect(table.getByRole('row', { name: /Judge/ })).toContainText('Set in the server file (pinned per self-test set).');
  await expect(table.getByRole('row', { name: /Embeddings/ })).toContainText('Set in the server file (pinned per knowledge index).');
  await expect(table.getByRole('row', { name: /Embeddings/ })).toContainText('No key');
  await expect(table.getByRole('row', { name: /Judge/ }).getByRole('button')).toHaveCount(0);
  await expect(page.getByText('Accounts that chose their own brain model: 1. They use your fallbacks behind it.')).toBeVisible();

  // Edit, pick, Save: a fallback with a smaller window warns but does not stop the save
  await brain.getByRole('button', { name: 'Edit' }).click();
  const dialog = page.getByRole('dialog', { name: 'Edit: Brain · strong' });
  await dialog.getByLabel('Model').selectOption('anthropic:claude-fixture-strong');
  await dialog.getByLabel('Fallback 1').selectOption('openai:gpt-fixture-large');
  await dialog.getByLabel('Fallback 2').selectOption('openrouter:open-fixture-small');
  await expect(dialog.getByRole('note')).toHaveText('Fallback 2 has a smaller window than the model (a warning only).');
  const outside = await dialog.evaluate(node => {
    const box = node.getBoundingClientRect();
    return [...node.querySelectorAll('select, input, button')].filter(child => child.getBoundingClientRect().right > box.right + 0.5).length;
  });
  expect(outside, 'every field and button stays inside the dialog').toBe(0);
  if (shots) await dialog.screenshot({ path: `${shots}/models-edit-dialog-1440.png` });
  await dialog.getByLabel('Fallback 2').selectOption('anthropic:claude-fixture-strong');
  await expect(dialog.getByRole('note')).toHaveText('A model is in the chain twice.');
  await expect(dialog.getByRole('button', { name: 'Save' })).toBeDisabled();
  await dialog.getByLabel('Fallback 2').selectOption('anthropic:claude-fixture-light');
  state.refuseNext = true;
  await dialog.getByRole('button', { name: 'Save' }).click();
  await expect(dialog.getByRole('alert')).toContainText('max_output_tokens 32000 is over the model\'s max_output 16000');
  await dialog.getByLabel('Note').fill('Strong first again');
  await dialog.getByRole('button', { name: 'Save' }).click();
  await expect(dialog).toHaveCount(0);
  await expect(page.getByRole('status').filter({ hasText: 'Saved. The next run uses it.' })).toBeVisible();
  await expect(chainOf(page, /Brain/).getByRole('listitem')).toHaveText(['1. claude-fixture-strong anthropic', '2. gpt-fixture-large openai', '3. claude-fixture-light anthropic']);
  const put = state.calls.filter(call => call.method === 'PUT').at(-1)!;
  expect(put.body).toEqual({ revision: 4, note: 'Strong first again', roles: { main: { model: 'anthropic:claude-fixture-strong',
    fallback: ['openai:gpt-fixture-large', 'anthropic:claude-fixture-light'] } } });
  await expect(page.getByRole('heading', { name: 'Changes' })).toBeVisible();
  await expect(page.locator('.admin-keys-changes li').first()).toContainText('owner saved the models, revision 5 “Strong first again”');

  // Test this chain: one line per link, in order
  await brain.getByRole('button', { name: 'Test this chain' }).click();
  const result = brain.getByRole('status');
  await expect(result.getByRole('listitem')).toHaveText(['gpt-fixture-large answered in 910 ms', 'claude-fixture-strong did not answer: too many requests right now',
    'spare-fixture-chat did not answer: no key is set']);
  expect(state.calls.at(-1)).toEqual({ method: 'POST', path: '/api/admin/routing/test', body: { role: 'main' } });
});

test('ADMIN-ROUTING no key: a first model with no key warns before and after saving, and a chain with no key at all cannot be saved', async ({ page }) => {
  await page.setViewportSize({ width: 1280, height: 1000 });
  const state = await host(page);
  await open(page);
  const brain = page.getByRole('table', { name: 'Models of the brain\'s roles' }).getByRole('row', { name: /Brain · strong/ });
  await brain.getByRole('button', { name: 'Edit' }).click();
  const dialog = page.getByRole('dialog', { name: 'Edit: Brain · strong' });
  await expect(dialog.getByLabel('Model').locator('option', { hasText: 'spare-fixture-chat' })).toHaveText(/· no key$/);
  await dialog.getByLabel('Model').selectOption('spare:spare-fixture-chat');
  await dialog.getByLabel('Fallback 1').selectOption('openai:gpt-fixture-large');
  await dialog.getByLabel('Fallback 2').selectOption('');
  await expect(dialog.getByRole('note')).toHaveText('spare-fixture-chat has no key: Brain runs on gpt-fixture-large until a key is set.');
  await dialog.getByRole('button', { name: 'Save' }).click();
  await expect(dialog).toBeHidden();
  expect(state.calls.at(-1)?.body).toEqual({ revision: 4, roles: { main: { model: 'spare:spare-fixture-chat', fallback: ['openai:gpt-fixture-large'] } } });
  await expect(page.getByRole('status').filter({ hasText: 'Saved. The next run uses it.' })).toContainText('spare-fixture-chat has no key: Brain runs on gpt-fixture-large until a key is set.');
  await expect(brain).toContainText('No key');
  await expect(brain.locator('.admin-routing-keyless')).toHaveText('spare-fixture-chat has no key: Brain runs on gpt-fixture-large until a key is set.');

  await brain.getByRole('button', { name: 'Edit' }).click();
  await dialog.getByLabel('Fallback 1').selectOption('');
  await expect(dialog.getByRole('note')).toHaveText('No model of this chain has a key: set a key for one of them in the keys list first.');
  await expect(dialog.getByRole('button', { name: 'Save' })).toBeDisabled();
});

test('ADMIN-ROUTING history: an earlier version is used again, and Back to the server file saves an empty route', async ({ page }) => {
  await page.setViewportSize({ width: 1280, height: 1000 });
  const state = await host(page);
  await open(page);
  await page.getByRole('button', { name: 'History' }).click();
  const history = page.getByRole('region', { name: 'History' });
  await expect(history.getByRole('listitem').first()).toContainText('Revision 3');
  await expect(history.getByRole('listitem').first()).toContainText('“Strong first”');
  await expect(history.getByRole('listitem').nth(1)).toContainText('The server file\'s models');
  await history.getByRole('listitem').first().getByRole('button', { name: 'Use this version again' }).click();
  await page.getByRole('dialog', { name: 'Use revision 3 again?' }).getByRole('button', { name: 'Use this version again' }).click();
  await expect(page.getByRole('status').filter({ hasText: 'Revision 3 is in use again.' })).toBeVisible();
  expect(state.calls.at(-1)).toEqual({ method: 'POST', path: '/api/admin/routing/restore', body: { revision: 3, current: 4 } });
  await expect(page.locator('.admin-keys-changes li').first()).toContainText('owner used the models of revision 3 again “Strong first”');
  await expect(page.locator('.admin-keys-changes li .admin-keys-when').first()).toHaveText('3 Dec 2026, 09:00 UTC');   // the day and the time, in UTC and labelled so

  await page.getByRole('region', { name: 'History' }).getByRole('button', { name: 'Back to the server file' }).click();
  await page.getByRole('dialog', { name: 'Go back to the server file\'s models?' }).getByRole('button', { name: 'Back to the server file' }).click();
  await expect(page.getByRole('status').filter({ hasText: 'The server file\'s models are in use again.' })).toBeVisible();
  expect(state.calls.at(-1)).toEqual({ method: 'PUT', path: '/api/admin/routing', body: { revision: 5, roles: {} } });
  await expect(page.getByText('The server file\'s models.', { exact: true })).toBeVisible();
});

for (const width of [1280, 390]) {
  test(`ADMIN-ROUTING fa ${width}px: right to left, model ids and chain numbers stay left to right, nothing overflows`, async ({ page }) => {
    await page.addInitScript(() => localStorage.setItem('agentogami_studio_language', 'fa'));
    await page.setViewportSize({ width, height: 1100 });
    await host(page);
    await open(page);
    await expect(page.locator('html')).toHaveAttribute('dir', 'rtl');
    const table = page.getByRole('table', { name: 'مدل‌های نقش‌های مغز' });
    await expect(table.getByRole('row', { name: /مغز · قوی/ })).toBeVisible();
    await expect(table.locator('.admin-routing-link').first()).toHaveAttribute('dir', 'ltr');
    await expect(table.getByRole('button', { name: 'آزمودن این زنجیره' }).first()).toBeVisible();
    const overflow = await page.evaluate(() => ({ page: document.documentElement.scrollWidth - document.documentElement.clientWidth,
      table: Math.max(0, ...[...document.querySelectorAll<HTMLElement>('.admin-routing .ui-table-wrap')].map(wrap => wrap.scrollWidth - wrap.clientWidth)) }));
    expect(overflow).toEqual({ page: 0, table: 0 });
    if (width === 390) await expect(page.locator('.admin-routing-table thead')).toHaveCSS('position', 'absolute');   // each role is a card
    if (shots) { await page.setViewportSize({ width, height: 2600 }); await page.locator('.admin-routing').screenshot({ path: `${shots}/models-fa-${width}.png` }); }
  });
}

for (const theme of ['light', 'dark'] as const) {
  for (const width of [1440, 390]) {
    test(`ADMIN-ROUTING ${theme} ${width}px: the Models section fits and has no sideways scroll`, async ({ page }) => {
      await page.addInitScript(() => localStorage.setItem('agentogami_theme', 'system'));
      await page.emulateMedia({ reducedMotion: 'reduce', colorScheme: theme });
      await page.setViewportSize({ width, height: 1100 });
      await host(page);
      await open(page);
      await expect(page.getByRole('table', { name: 'Models of the brain\'s roles' })).toBeVisible();
      expect(await page.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth)).toBe(0);
      if (shots) { await page.setViewportSize({ width, height: 2600 }); await page.locator('.admin-routing').screenshot({ path: `${shots}/models-${theme}-${width}.png` }); }
    });
  }
}
