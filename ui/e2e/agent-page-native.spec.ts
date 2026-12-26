import { expect, test } from '@playwright/test';
import { openAgentTab } from './agent-tabs';
import { viewStorageKey } from '../src/store/viewKey';

test('T05.10 native documents read edit save and reload through authenticated api file routes', async ({ page, request }, info) => {
  const base = process.env.HOME_NATIVE_BASE!;
  const workspace = process.env.AGENT_PAGE_WORKSPACE!;
  const token = process.env.HOME_NATIVE_TOKEN!;
  expect(base).toMatch(/^http:\/\/127\.0\.0\.1:\d+$/);
  const path = `/api/workspaces/${encodeURIComponent(workspace)}/files/needs/user-needs.md`;
  const headers = { Authorization: `Bearer ${token}`, 'X-Authority': 'brain' };
  const initial = '# Requirements\nAnswer questions from my knowledge notes.';
  const edited = '# Requirements\nAnswer questions from my knowledge notes.\nCite the source document.';
  const previous = await request.get(`${base}${path}`, { headers });
  expect([200, 404]).toContain(previous.status()); // A new workspace has no document yet: a file never written is a 404.
  const original = previous.ok() ? await previous.json() : null;
  try {
    const seed = await request.put(`${base}${path}`, { headers, data: { content: initial } });
    expect(seed.ok()).toBe(true);
    await page.addInitScript(value => localStorage.setItem('agentogami_token', value), token);
    // Other legacy chrome is outside this migration; file operations must use the real host.
    await page.route('**/v1/**', route => {
      if (new URL(route.request().url()).pathname.includes('/files/')) return route.continue();
      expect(route.request().method()).toBe('GET');
      return route.fulfill({ json: { pending: [], agents: [], workspaces: [], choices: [], tools: [], secrets: [], diffs: [] } });
    });
    const files: { path: string; method: string; body: unknown }[] = [];
    const admissions: string[] = [];
    page.on('request', value => {
      const pathname = new URL(value.url()).pathname;
      // The host's file routes on either serving layer (a /v1 file call is the regression this guards); not the font files.
      if ((pathname.startsWith('/api/') || pathname.startsWith('/v1/')) && pathname.includes('/files/')) files.push({ path: pathname, method: value.method(),
        body: value.method() === 'PUT' ? value.postDataJSON() : null });
      if (value.method() === 'POST' && pathname.endsWith('/runs')) admissions.push(pathname);
    });
    // 05.27: the workspace documents are the Files tab, which only Advanced shows; this person chose Advanced.
    await page.addInitScript(([key]) => localStorage.setItem(key, 'advanced'), [viewStorageKey(token)]);
    await page.goto(`/workspaces/${encodeURIComponent(workspace)}/agent/files`);
    // RF-22: PROJECT.md is the first document; the needs file is the next one.
    await page.locator('.ops-doc-pick', { hasText: 'user-needs.md' }).click();
    await page.getByRole('button', { name: 'Source', exact: true }).click();
    // the Source view itself: the page's header shows the recorded purpose in one line too
    await expect(page.locator('pre.ops-pre')).toHaveText(initial);
    await page.getByRole('button', { name: 'edit — an edit is a requirement change', exact: true }).click();
    await page.getByRole('textbox', { name: 'Edit user-needs.md', exact: true }).fill(edited);
    const saved = page.waitForResponse(value => new URL(value.url()).pathname === path && value.request().method() === 'PUT');
    await page.getByRole('button', { name: 'Save my edit', exact: true }).click();
    expect((await saved).ok()).toBe(true);
    await expect(page.getByText('Saved — this is a requirement change.', { exact: false })).toBeVisible();
    await expect(page.locator('pre.ops-pre')).toHaveText(edited);
    await page.reload();
    // The Files tab opens on PROJECT.md again after a reload (RF-22): pick the needs file before its Source view.
    await page.locator('.ops-doc-pick', { hasText: 'user-needs.md' }).click();
    await page.getByRole('button', { name: 'Source', exact: true }).click();
    await expect(page.locator('pre.ops-pre')).toHaveText(edited);
    const persisted = await request.get(`${base}${path}`, { headers });
    expect(persisted.ok()).toBe(true);
    expect(await persisted.json()).toEqual({ path: 'needs/user-needs.md', content: edited });
    expect(files.filter(value => value.path === path).length).toBeGreaterThanOrEqual(4); // Initial read, save, invalidation read, reload read.
    // The list reads each of the other documents too, to show only the ones that exist; nothing else is asked of the file routes.
    const listed = ['design/system-prompt.md', 'decision-log.md', 'design/proposed-spec.json']
      .map(name => `/api/workspaces/${encodeURIComponent(workspace)}/files/${name}`);
    expect(files.filter(value => value.path !== path && !(value.method === 'GET' && listed.includes(value.path)))).toEqual([]);
    expect(files.filter(value => value.method === 'PUT')).toEqual([{ path, method: 'PUT', body: { content: edited } }]);
    expect(admissions).toEqual([]);
    await page.screenshot({ path: info.outputPath('native-document-after-reload.png'), fullPage: true });
  } finally {
    if (original !== null) {
      const restored = await request.put(`${base}${path}`, { headers, data: { content: original.content } });
      expect(restored.ok()).toBe(true);
    } // Newly seeded files are removed by the harness's temporary-workspace cleanup.
  }
});

test('T05.25 native host keeps the same brain session through Design, Tools, collapse and reload without navigation admissions', async ({ page }, info) => {
  const workspace = process.env.AGENT_PAGE_WORKSPACE!;
  await page.addInitScript(token => localStorage.setItem('agentogami_token', token), process.env.HOME_NATIVE_TOKEN!);
  await page.route('**/v1/**', route => {
    expect(route.request().method()).toBe('GET');
    return route.fulfill({ json: { pending: [], agents: [], workspaces: [], choices: [], tools: [], secrets: [], diffs: [] } });
  });
  const writes: { path: string; input: string }[] = [];
  page.on('request', request => {
    if (request.method() === 'POST') writes.push({ path: decodeURIComponent(new URL(request.url()).pathname), input: request.postDataJSON().input });
  });
  await page.goto(`/workspaces/${workspace}/studio`);
  await expect(page).toHaveURL(new RegExp(`/agent/design$`));
  const box = page.getByRole('textbox', { name: 'Message Brain' });
  await box.fill('Keep my design conversation across agent tabs.');
  await page.getByRole('button', { name: 'Send', exact: true }).click();
  await expect(page.getByText('Your first native design is saved.', { exact: true })).toHaveCount(1);
  const nav = page.getByRole('navigation', { name: 'Agent tabs' });
  await openAgentTab(page, 'Tools');
  await page.getByRole('button', { name: 'Ask Brain', exact: true }).click();
  await expect(page.getByText('Your first native design is saved.', { exact: true })).toHaveCount(1);
  await box.fill('Continue that same design from Tools.');
  await page.getByRole('button', { name: 'Send', exact: true }).click();
  await expect(page.getByText('Your shared native design continues.', { exact: true })).toHaveCount(1);
  await page.getByRole('button', { name: 'Ask Brain', exact: true }).click();
  await page.reload();
  await expect(page.getByRole('button', { name: 'Ask Brain', exact: true })).toHaveAttribute('aria-expanded', 'false');
  await page.getByRole('button', { name: 'Ask Brain', exact: true }).click();
  await expect(page.getByText('Keep my design conversation across agent tabs.', { exact: true })).toHaveCount(1);
  await expect(page.getByText('Continue that same design from Tools.', { exact: true })).toHaveCount(1);
  await expect(page.getByText('Your shared native design continues.', { exact: true })).toHaveCount(1);
  await openAgentTab(page, 'Agent');
  await expect(page.getByText('Your shared native design continues.', { exact: true })).toHaveCount(1);
  expect(writes).toEqual([
    { path: `/api/sessions/brain:${workspace}/runs`, input: 'Keep my design conversation across agent tabs.' },
    { path: `/api/sessions/brain:${workspace}/runs`, input: 'Continue that same design from Tools.' },
  ]);
  await page.screenshot({ path: info.outputPath('native-shared-design-after-reload.png'), fullPage: true });
});
