import { expect, test, type Page } from '@playwright/test';

// The Models and keys page's provider keys (hosts/admin_keys.py), Studio side. The host is mocked at the network with the contract of
// the keys routes (error bodies {detail, code}, plus the check's steps). Journeys: rotate a key (a key the provider refuses is not
// saved; an unclear check offers "Save without check"), put the previous key back, and read the page in Persian on a phone; plus the
// first-run line on Home, which only the operator sees.
const unavailable = { state: 'unavailable', data: null, reason: 'not projected' };
const tenants = { tenants: [{ tenant_id: 'tenant-private-id', runs: [], operations: [], approvals: [], pending_approvals: 0,
  expired_pending_approvals: 0, budget_scopes: [], ledger: unavailable, residency: unavailable, admission: unavailable, workspaces: unavailable }] };
const PASTED = 'sk-test-pasted-0123456789WXYZ';
const REFUSED = 'sk-test-refused-0123456789';
const UNCLEAR = 'sk-test-unclear-0123456789QRST';

function keysPage(saved: string | null) {
  return {
    store: 'on', store_setting: 'AGENTOGAMI_PROVIDER_KEYS', first_run: false,
    tenants_own_keys: { accounts: 2, by_provider: { anthropic: 1, openai: 2 } },
    keys: [
      { ref: 'openai_api_key', providers: ['openai'], roles: ['main', 'summarizer', 'client'], address: 'https://api.openai.com', settable: true,
        source: 'set_here', hint: saved ?? 'k9Qz', set_at: '2026-12-02T10:14:00Z', set_by: 'owner',
        previous: { hint: saved ? 'k9Qz' : 'a1B2', set_at: '2026-11-20T09:00:00Z' }, last_used_day: '2026-12-09',
        live_agents: { count: 3, source: 'server_file' } },
      { ref: 'anthropic_api_key', providers: ['anthropic'], roles: ['main.fallback.1', 'client.fallback.1'], address: 'https://api.anthropic.com',
        settable: true, source: 'server', hint: null, set_at: null, set_by: null, previous: null, last_used_day: '2026-12-09',
        live_agents: { count: 3, source: 'server_file' } },
      { ref: 'openrouter_api_key', providers: ['openrouter'], roles: ['embedding'], address: 'https://openrouter.ai', settable: true,
        source: 'missing', hint: null, set_at: null, set_by: null, previous: null, last_used_day: null, live_agents: { count: 3, source: 'server_file' } },
    ],
    changes: [{ at: '2026-12-02T10:14:00Z', actor: 'owner', action: 'key_set', target: 'openai_api_key', hint: 'k9Qz' }],
  };
}
const models = { source: 'deploy file', models: [
  { role: 'main', provider: 'openai', model: 'gpt-fixture', input_usd_per_mtok: 2, output_usd_per_mtok: 10, cache_read_usd_per_mtok: 0.2,
    cache_write_usd_per_mtok: 2, window: 200000, max_output: 128000 }] };

type Host = { saved: string | null; restored: boolean; calls: { method: string; path: string; body: unknown }[] };

async function host(page: Page, { operator = true, keysMissing = 0 } = {}): Promise<Host> {
  const state: Host = { saved: null, restored: false, calls: [] };
  await page.route('**/v1/**', route => route.fulfill({ json: { pending: [], agents: [], workspaces: [], choices: [], tools: [], secrets: [], diffs: [] } }));
  await page.route(/\/api\//, async route => {
    const request = route.request();
    const path = new URL(request.url()).pathname;
    if (!path.startsWith('/api/')) return route.continue();
    const method = request.method();
    if (path === '/api/auth/session') return route.fulfill({ json: { google: true, signed_in: true, email: 'owner@example.com', name: 'Owner Person' } });
    if (path === '/api/admin/tenants') return operator ? route.fulfill({ json: tenants }) : route.fulfill({ status: 404, json: { detail: 'Not Found' } });
    if (path === '/api/home') return route.fulfill({ json: { agents: [] } });
    if (path === '/api/inbox') return route.fulfill({ json: { approvals: [], questions: [], count: 0 } });
    if (path === '/api/admin/system') return route.fulfill({ json: { version: '1.0.0', contracts_version: '7.0.0', healthy: true, google_signin: true,
      web_search: false, knowledge_embeddings: false, brain_skills: false, keys_missing: keysMissing } });
    if (path === '/api/admin/models') return route.fulfill({ json: models });
    if (path === '/api/admin/keys' && method === 'GET') return route.fulfill({ json: keysPage(state.saved) });
    if (path.startsWith('/api/admin/keys/')) {
      const body = request.postDataJSON() as Record<string, unknown> | null;
      state.calls.push({ method, path, body });
      if (method === 'PUT') {
        const key = String(body?.key);
        if (key === REFUSED) return route.fulfill({ status: 422, json: { detail: 'The provider refused this key. Nothing was saved.', code: 'key_refused',
          steps: [{ step: 'reach', ok: true, outcome: 'ok', status: null }, { step: 'key', ok: false, outcome: 'key_refused', status: 401 }] } });
        if (key === UNCLEAR && !body?.skip_check) return route.fulfill({ status: 409, json: { detail: 'unclear', code: 'unchecked',
          steps: [{ step: 'reach', ok: true, outcome: 'ok', status: null }, { step: 'key', ok: false, outcome: 'not_found', status: 404 }] } });
        state.saved = key.slice(-4);
        return route.fulfill({ json: { ...keysPage(state.saved).keys[0], steps: [] } });
      }
      if (path.endsWith('/restore')) { state.restored = true; return route.fulfill({ json: keysPage(state.saved).keys[0] }); }
      if (path.endsWith('/test')) return route.fulfill({ json: { ok: true, steps: [{ step: 'reach', ok: true, outcome: 'ok', status: null },
        { step: 'key', ok: true, outcome: 'ok', status: 200 }] } });
    }
    return route.fulfill({ status: 404, json: { detail: 'Not Found' } });
  });
  return state;
}

test('ADMIN-KEYS: the operator rotates a key in three clicks; a refused key is not saved; an unclear check can be saved without it', async ({ page }) => {
  await page.setViewportSize({ width: 1440, height: 1000 });
  const state = await host(page);
  await page.goto('/admin/models');
  await expect(page.locator('.operator-content h1')).toHaveText('Models and keys');
  const table = page.getByRole('table', { name: 'Provider keys' });
  const openai = table.getByRole('row', { name: /openai_api_key/ });
  await expect(openai).toContainText('…k9Qz');
  await expect(openai).toContainText('Brain, Summaries, Built agents');
  await expect(table.getByRole('row', { name: /anthropic_api_key/ })).toContainText('Brain backup 1');
  await expect(table.getByRole('row', { name: /openrouter_api_key/ })).toContainText('Missing');
  await expect(page.getByText('Live agents (3) use the server\'s key file')).toBeVisible();
  await expect(page.getByText('Accounts with their own key: 2 (anthropic 1, openai 2).')).toBeVisible();
  await expect(page.getByRole('heading', { name: 'Changes' })).toBeVisible();

  await openai.getByRole('button', { name: 'Replace' }).click();
  const dialog = page.getByRole('dialog', { name: 'Replace the key for openai_api_key' });
  await expect(dialog).toContainText('Sent only to https://api.openai.com');
  const field = dialog.getByLabel('New key');
  await expect(field).toHaveAttribute('type', 'password');
  await field.fill(REFUSED);
  await dialog.getByRole('button', { name: 'Check and save' }).click();
  await expect(dialog.getByRole('alert')).toContainText('The provider refused this key. Nothing was saved.');
  await expect(dialog.getByRole('button', { name: 'Save without check' })).toHaveCount(0);

  await field.fill(UNCLEAR);
  await dialog.getByRole('button', { name: 'Check and save' }).click();
  await expect(dialog.getByRole('alert')).toContainText('the provider has no model list to check against');
  await dialog.getByRole('button', { name: 'Save without check' }).click();
  await expect(dialog).toHaveCount(0);
  await expect(page.getByRole('status').filter({ hasText: 'Saved.' })).toContainText('QRST');
  await expect(openai).toContainText('…QRST');
  expect(state.calls.filter(call => call.method === 'PUT').map(call => call.body)).toEqual([
    { key: REFUSED, skip_check: false }, { key: UNCLEAR, skip_check: false }, { key: UNCLEAR, skip_check: true }]);
  const shown = await page.content();
  for (const key of [REFUSED, UNCLEAR]) expect(shown.includes(key.slice(0, -4)), 'a pasted key is never left in the page').toBe(false);

  // Rotate in three clicks (Replace, paste, Check and save), then put the previous key back
  await openai.getByRole('button', { name: 'Replace' }).click();
  await page.getByRole('dialog').getByLabel('New key').fill(PASTED);
  await page.getByRole('dialog').getByRole('button', { name: 'Check and save' }).click();
  await expect(openai).toContainText('…WXYZ');
  await openai.getByRole('button', { name: /Put back …/ }).click();
  await page.getByRole('dialog').getByRole('button', { name: 'Put it back' }).click();
  await expect.poll(() => state.restored).toBe(true);
  expect(state.calls.at(-1)).toEqual({ method: 'POST', path: '/api/admin/keys/openai_api_key/restore', body: null });

  await openai.getByRole('button', { name: 'Test' }).click();
  await expect(openai.getByRole('status')).toContainText('The provider accepted the key.');
});

for (const width of [1280, 390]) {
  test(`ADMIN-KEYS fa ${width}px: the page reads right to left, references and hints stay left to right, and nothing overflows`, async ({ page }) => {
    await page.addInitScript(() => localStorage.setItem('agentogami_studio_language', 'fa'));
    await page.setViewportSize({ width, height: 1000 });
    await host(page);
    await page.goto('/admin/models');
    await expect(page.locator('.operator-content h1')).toHaveText('مدل‌ها و کلیدها');
    await expect(page.getByRole('heading', { name: 'کلیدهای ارائه‌دهنده' })).toBeVisible();
    await expect(page.locator('.admin-keys-ref', { hasText: 'openai_api_key' }).first()).toHaveAttribute('dir', 'ltr');
    await expect(page.locator('.admin-keys-hint', { hasText: 'k9Qz' }).first()).toHaveAttribute('dir', 'ltr');
    await expect(page.getByRole('button', { name: 'جایگزینی' }).first()).toBeVisible();
    const overflow = await page.evaluate(() => ({ page: document.documentElement.scrollWidth - document.documentElement.clientWidth,
      table: Math.max(0, ...[...document.querySelectorAll<HTMLElement>('.admin-keys .ui-table-wrap')].map(wrap => wrap.scrollWidth - wrap.clientWidth)) }));
    expect(overflow).toEqual({ page: 0, table: 0 });
    if (width === 390) await expect(page.locator('.admin-keys-table thead')).toHaveCSS('position', 'absolute');   // each key is a card
  });
}

test('ADMIN-KEYS home: the operator sees one line while the brain has no model key; nobody else does', async ({ page }) => {
  await host(page, { keysMissing: 1 });
  await page.goto('/');
  const line = page.getByRole('status').filter({ hasText: 'The brain has no model key yet.' });
  await expect(line).toBeVisible();
  await expect(line.getByRole('link', { name: 'Set one in Operator → Models and keys' })).toHaveAttribute('href', '/admin/models');
});

test('ADMIN-KEYS home: a person who is not the operator never sees the line', async ({ page }) => {
  await host(page, { operator: false, keysMissing: 1 });
  await page.goto('/');
  await expect(page.locator('.agent-home')).toBeVisible();
  await expect(page.getByText('The brain has no model key yet.')).toHaveCount(0);
});
