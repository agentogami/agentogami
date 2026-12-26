import { expect, test } from '@playwright/test';
import type { Response } from '@playwright/test';

test('T05.10 native Vault stores rotates tests introspects and revokes without exposing values', async ({ page }, info) => {
  const workspace = process.env.OPERATOR_NATIVE_WORKSPACE!;
  const prefix = `/api/workspaces/${encodeURIComponent(workspace)}`;
  const name = 'ops-db';
  const ref = `secret_ref://${workspace}/${name}`;
  const original = 'sqlite:///native-vault-original-canary?mode=ro';
  const rotated = 'sqlite:///native-vault-rotated-canary?mode=ro';
  const responses: Response[] = [];
  const legacy: string[] = [];
  const writes: string[] = [];
  const errors: string[] = [];
  const panelPath = (path: string) => /\/(?:vault(?:\/|$)|connections(?:\/|$))/.test(path);
  page.on('pageerror', error => errors.push(error.message));
  page.on('request', request => {
    const path = new URL(request.url()).pathname;
    if (path.startsWith('/v1/') && panelPath(path)) legacy.push(path);
    if (request.method() !== 'GET') writes.push(`${request.method()} ${path}`);
  });
  page.on('response', response => {
    if (panelPath(new URL(response.url()).pathname)) responses.push(response);
  });
  await page.route('**/v1/**', route => panelPath(new URL(route.request().url()).pathname)
    ? route.fulfill({ status: 410, json: { error: 'Use the authenticated product host for Vault.' } })
    : route.fulfill({ json: { pending: [], agents: [], workspaces: [], choices: [], tools: [], secrets: [] } }));
  await page.addInitScript(token => localStorage.setItem('agentogami_token', token), process.env.OPERATOR_NATIVE_TOKEN!);
  const vaultReads = () => responses.filter(response => new URL(response.url()).pathname === `${prefix}/vault`
    && response.request().method() === 'GET' && response.status() === 200).length;
  const postResponse = (path: string) => page.waitForResponse(response => new URL(response.url()).pathname === path
    && response.request().method() === 'POST');
  async function expectNoValues() {
    const surfaces = await page.evaluate(() => JSON.stringify({
      dom: document.documentElement.outerHTML,
      inputs: Array.from(document.querySelectorAll('input')).map(input => input.value),
      local: { ...localStorage }, session: { ...sessionStorage },
    }));
    expect([original, rotated].some(value => surfaces.includes(value)), 'submitted values stay out of browser storage and later DOM').toBe(false);
  }

  // the Vault is Advanced > Key since Studio redesign slice 5 (screens/AgentAdvanced.tsx); /agent/knowledge now opens Settings
  await page.goto(`/workspaces/${encodeURIComponent(workspace)}/agent/advanced/key`);
  await expect.poll(vaultReads, { message: 'Vault metadata must come from the authenticated /api host' }).toBe(1);
  await page.getByLabel('Credential name', { exact: true }).fill(name);
  await page.getByLabel('Credential kind', { exact: true }).selectOption('db_dsn');
  await page.getByLabel('Credential value', { exact: true }).fill(original);
  await page.getByLabel('Scopes', { exact: true }).fill('read');
  const storedResponse = postResponse(`${prefix}/vault/secrets`);
  await page.getByRole('button', { name: 'Store in vault', exact: true }).click();
  const stored = await storedResponse;
  expect(stored.status()).toBe(201);
  expect(await stored.json()).toEqual({ ref });
  await expect(page.getByLabel('Credential value', { exact: true })).toHaveValue('');
  await expect(page.getByText(name, { exact: true })).toBeVisible();
  await expectNoValues();

  const readsBeforeReload = vaultReads();
  await page.reload();
  await expect(page.getByText(name, { exact: true })).toBeVisible();
  await expect.poll(vaultReads).toBeGreaterThan(readsBeforeReload);
  await expect(page.getByText(ref, { exact: true })).toBeVisible();
  await expect(page.getByText('never tested', { exact: true })).toBeVisible();
  await expectNoValues();

  await page.getByRole('button', { name: 'Rotate…', exact: true }).click();
  await page.getByLabel(`New value for ${name}`, { exact: true }).fill(rotated);
  const rotatedResponse = postResponse(`${prefix}/vault/secrets/${encodeURIComponent(name)}/rotate`);
  await page.getByRole('button', { name: 'Rotate', exact: true }).click();
  const changed = await rotatedResponse;
  expect(changed.status()).toBe(200);
  expect(await changed.json()).toEqual({ ref });
  await expect(page.getByLabel(`New value for ${name}`, { exact: true })).toHaveCount(0);
  await expect(page.getByText(ref, { exact: true })).toBeVisible();
  await expectNoValues();

  const testedResponse = postResponse(`${prefix}/connections/test`);
  await page.getByRole('button', { name: 'Test connection', exact: true }).click();
  const tested = await testedResponse;
  expect(tested.status()).toBe(200);
  expect(await tested.json()).toMatchObject({ ok: true, name, kind: 'db_dsn', error: null });
  await expect(page.getByText('connection tested', { exact: true })).toBeVisible();
  const shapeResponse = postResponse(`${prefix}/connections/introspect`);
  await page.getByRole('button', { name: 'See its shape (never row data)', exact: true }).click();
  const shape = await shapeResponse;
  expect(shape.status()).toBe(200);
  expect(await shape.json()).toEqual({ engine: 'sqlite', schemas: [{ name: 'main', tables: [{
    name: 'orders', columns: [{ name: 'id', type: 'INTEGER', nullable: true },
      { name: 'item', type: 'TEXT', nullable: true }], row_count: 1, foreign_keys: [],
  }] }] });
  await expect(page.getByText(/"row_count": 1/)).toBeVisible();
  expect(await page.locator('body').innerText()).not.toContain('native-private-row-canary');

  const revokedResponse = postResponse(`${prefix}/vault/secrets/${encodeURIComponent(name)}/revoke`);
  await page.getByRole('button', { name: 'Revoke', exact: true }).click();
  const revoked = await revokedResponse;
  expect(revoked.status()).toBe(200);
  expect(await revoked.json()).toEqual({ revoked: true });
  await expect(page.getByText('revoked', { exact: true })).toBeVisible();
  await expect(page.getByText(/The Brain can build on it now/)).toHaveCount(0);
  await expect(page.getByRole('button', { name: 'Test connection', exact: true })).toHaveCount(0);
  await expectNoValues();
  const bodies = await Promise.all(responses.map(response => response.text()));
  expect(bodies.some(body => [original, rotated, 'native-private-row-canary'].some(value => body.includes(value))),
    'Vault responses and introspection contain metadata only').toBe(false);
  expect(writes).toEqual([
    `POST ${prefix}/vault/secrets`, `POST ${prefix}/vault/secrets/${name}/rotate`,
    `POST ${prefix}/connections/test`, `POST ${prefix}/connections/introspect`,
    `POST ${prefix}/vault/secrets/${name}/revoke`,
  ]);
  expect(legacy).toEqual([]);
  expect(errors).toEqual([]);
  await page.screenshot({ path: info.outputPath('native-vault-revoked-readback.png'), fullPage: true });
});

test('T05.10 native Versions reads current design and complete stored diff after reload without writes', async ({ page }, info) => {
  const workspace = process.env.OPERATOR_NATIVE_WORKSPACE!;
  const operator = process.env.OPERATOR_NATIVE_TOKEN!;
  const prefix = `/api/workspaces/${encodeURIComponent(workspace)}`;
  const expected = [`${prefix}/spec/current`, `${prefix}/spec-diffs`, `${prefix}/spec-diffs/v1-v2`];
  const reads: string[] = [];
  const legacyReads: string[] = [];
  const writes: string[] = [];
  const errors: string[] = [];
  page.on('pageerror', error => errors.push(error.message));
  page.on('request', req => {
    const path = new URL(req.url()).pathname;
    if (req.method() !== 'GET') writes.push(path);
    if (path.startsWith('/v1/') && /\/spec(?:\/|-diffs)/.test(path)) legacyReads.push(path);
  });
  page.on('response', response => {
    const path = new URL(response.url()).pathname;
    if (expected.includes(path) && response.status() === 200) reads.push(path);
  });
  // Only unrelated retained shell reads are stubbed; Versions must reach the host.
  await page.route('**/v1/**', route => /\/spec(?:\/|-diffs)/.test(new URL(route.request().url()).pathname)
    ? route.continue()
    : route.fulfill({ json: { pending: [], agents: [], workspaces: [], choices: [], tools: [], secrets: [] } }));
  await page.addInitScript(token => localStorage.setItem('agentogami_token', token), operator);
  await page.goto(`/workspaces/${encodeURIComponent(workspace)}/agent/versions`);
  for (let visit = 0; visit < 2; visit++) {
    if (visit) await page.reload();
    await expect(page.getByRole('heading', { name: 'Versions', exact: true })).toBeVisible();
    await expect(page.getByText('Version 2 · built, not live yet', { exact: true })).toBeVisible();
    await expect(page.getByText('memory · knowledge', { exact: true })).toBeVisible();
    await expect(page.getByText('Change v1 → v2', { exact: true })).toBeVisible();
    await expect(page.getByText('4 changes', { exact: true })).toBeVisible();   // knowledge added, web_search removed, temperature, the instructions
    await expect(page.getByText('knowledge', { exact: true })).toBeVisible();
    await expect(page.getByText('web_search', { exact: true })).toBeVisible();
    await expect(page.getByText('temperature: 0.2 → 0.4', { exact: true })).toBeVisible();
    await expect(page.getByText("the agent's instructions changed", { exact: true })).toBeVisible();
    await expect(page.getByText('driven by your saved confirmation', { exact: true })).toBeVisible();
    await expect.poll(() => expected.map(path => reads.filter(read => read === path).length)).toEqual([visit + 1, visit + 1, visit + 1]);
  }
  await page.screenshot({ path: info.outputPath('native-versions-readback.png'), fullPage: true });
  expect(legacyReads).toEqual([]);
  expect(writes).toEqual([]);
  expect(errors).toEqual([]);
});

test('T05.10 native restore retries its committed receipt and reloads the restored design', async ({ page }, info) => {
  const workspace = process.env.RESTORE_NATIVE_WORKSPACE!;
  const prefix = `/api/workspaces/${encodeURIComponent(workspace)}`;
  const bodies: { to: number; request_id: string }[] = [];
  const errors: string[] = [];
  let committed: Record<string, unknown> | undefined;
  page.on('pageerror', error => errors.push(error.message));
  // Shell compatibility reads only; the restore/current/diff surfaces hit the native host.
  await page.route('**/v1/**', route => route.fulfill({ json: {
    pending: [], agents: [], workspaces: [], choices: [], tools: [], secrets: [],
  } }));
  await page.route(`**${prefix}/spec/rollback`, async route => {
    bodies.push(route.request().postDataJSON());
    if (bodies.length === 1) {
      const response = await route.fetch();
      expect(response.status()).toBe(200);
      committed = await response.json();
      // Simulate a lost acknowledgement AFTER the real durable host commit.
      await route.abort('failed');
    } else {
      await route.continue();
    }
  });
  await page.addInitScript(token => localStorage.setItem('agentogami_token', token), process.env.RESTORE_NATIVE_TOKEN!);
  await page.goto(`/workspaces/${encodeURIComponent(workspace)}/agent/versions`);
  await expect(page.getByText('Version 2 · built, not live yet', { exact: true })).toBeVisible();
  await page.getByRole('button', { name: /Return to v1/ }).click();
  // the button names what every return does: this agent is not live, so there is no live agent to restart
  const confirm = page.getByRole('button', { name: 'Confirm: return to version 1', exact: true });
  await confirm.click();
  // The current binding read can already show v1 even though the response was lost.
  await expect.poll(() => bodies.length).toBe(1);
  await expect(page.getByText('Version 1 · built, not live yet', { exact: true })).toBeVisible();
  expect(committed).toMatchObject({ rolled_back_to: 1, profile: 'assist', conversation: 'retained' });
  // Reload starts with the committed native read, not a successful-response cache.
  await page.reload();
  await expect(page.getByText('Version 1 · built, not live yet', { exact: true })).toBeVisible();
  const retry = await page.request.post(`${prefix}/spec/rollback`, {
    headers: { Authorization: `Bearer ${process.env.RESTORE_NATIVE_TOKEN!}` }, data: bodies[0],
  });
  expect(retry.status()).toBe(200);
  expect(await retry.json()).toEqual(committed);
  const run = await page.request.post(`${prefix}/agent/runs`, {
    headers: { Authorization: `Bearer ${process.env.RESTORE_NATIVE_TOKEN!}` },
    data: { input: 'Run the restored design', request_key: 'native-restored-run' },
  });
  expect(run.status()).toBe(202);
  expect(errors).toEqual([]);
  await page.screenshot({ path: info.outputPath('native-restore-current.png'), fullPage: true });
});

test('T05.29 native operator scope controls routes, tenant data, named links and auth changes', async ({ page, request }, info) => {
  const base = process.env.OPERATOR_NATIVE_BASE!;
  const operator = process.env.OPERATOR_NATIVE_TOKEN!;
  const ordinary = process.env.OPERATOR_NATIVE_READER!;
  const foreign = process.env.OPERATOR_NATIVE_FOREIGN!;
  expect(base).toMatch(/^http:\/\/127\.0\.0\.1:\d+$/);
  const errors: string[] = [];
  page.on('pageerror', error => errors.push(error.message));
  const writes: string[] = [];
  page.on('request', req => { if (req.method() !== 'GET') writes.push(req.url()); });
  await page.route('**/v1/**', route => route.fulfill({ json: { pending: [], agents: [], workspaces: [], choices: [], tools: [], secrets: [], diffs: [] } }));
  await page.addInitScript(token => {
    if (localStorage.getItem('agentogami_token') === null) localStorage.setItem('agentogami_token', token);
  }, operator);
  await page.goto('/admin');
  await expect(page).toHaveURL(/\/admin\/overview$/);
  await expect(page.getByRole('link', { name: 'Operator helper', exact: true })).toBeVisible();
  expect(await page.locator('body').innerText()).not.toContain('Foreign operator private agent');
  await page.screenshot({ path: info.outputPath('native-operator-overview.png'), fullPage: true });
  for (const [path, name] of [['overview', 'Overview'], ['tenants', 'Your account'], ['usage', 'Usage & spend'], ['models', 'Models and keys']]) {
    await page.getByRole('navigation', { name: 'Operator sections' }).getByRole('link', { name, exact: true }).click();
    await page.reload();
    await expect(page.getByRole('heading', { name, exact: true })).toBeVisible();
    expect(await page.locator('body').innerText()).not.toMatch(/ws_[0-9a-f]{12}|tenant-id|LEDGER UNAVAILABLE/);
  }
  await page.goto('/admin/overview');
  await page.getByRole('link', { name: 'Operator helper', exact: true }).click();
  await expect(page.getByRole('heading', { name: 'Operator helper', exact: true })).toBeVisible();
  await expect(page).toHaveURL(/\/agent\/design$/);
  await page.goto('/admin/overview');

  // Cross-tab rotation uses the shell's actual storage boundary, not a role switch.
  const peer = await page.context().newPage();
  await peer.goto('/admin/overview');
  await peer.evaluate(token => localStorage.setItem('agentogami_token', token), ordinary);
  await expect(page.getByRole('heading', { name: 'Operator access required' })).toBeVisible();
  await page.getByRole('button', { name: 'User menu', exact: true }).click();
  await expect(page.getByRole('link', { name: 'Operator area', exact: true })).toHaveCount(0);
  await expect(page.getByRole('link', { name: 'Operator helper', exact: true })).toHaveCount(0);
  await peer.close();

  // Every direct destination remains refused by the actual protected API.
  for (const path of ['overview', 'tenants', 'usage', 'models', 'audit']) {
    await page.goto(`/admin/${path}`);
    await expect(page.getByRole('heading', { name: 'Operator access required' })).toBeVisible();
    await expect(page.getByRole('navigation', { name: 'Operator sections' })).toHaveCount(0);
  }
  for (const [token, status] of [[operator, 200], [ordinary, 404], [foreign, 200], ['', 401]] as const) {
    const response = await request.get(`${base}/api/admin/tenants`, { headers: token ? { Authorization: `Bearer ${token}` } : {} });
    expect(response.status()).toBe(status);
    if (token === foreign) expect((await response.json()).tenants[0].tenant_id).toBe('t2');
  }
  expect(writes).toEqual([]);
  expect(errors).toEqual([]);
});
