import { expect, test } from '@playwright/test';

test('T05.16 a real designer build retains its acknowledged decision after pending IDs disappear', async ({ page, request }, info) => {
  test.setTimeout(60_000);
  const base = process.env.STUDIO_NATIVE_BASE!;
  const workspace = process.env.STUDIO_NATIVE_WORKSPACE!;
  const token = process.env.STUDIO_NATIVE_TOKEN!;
  expect(base).toMatch(/^http:\/\/127\.0\.0\.1:\d+$/);
  await page.addInitScript(value => localStorage.setItem('agentogami_token', value), token);
  await page.route('**/v1/**', route => {
    expect(route.request().method()).toBe('GET');
    return route.fulfill({ json: { pending: [], agents: [], workspaces: [], choices: [] } });
  });
  let decisionPosted = false;
  let terminalWithoutPending = false;
  let release!: () => void;
  const gate = new Promise<void>(resolve => { release = resolve; });
  const writes: unknown[] = [];
  page.on('response', async response => {
    if (decisionPosted && /\/api\/workspaces\/.+\/brain\/runs\/.+$/.test(new URL(response.url()).pathname) && response.ok()) {
      // Chromium may already have released a superseded poll's body; a later poll carries the terminal state.
      const result = await response.json().catch(() => null);
      if (result?.status === 'completed' && result.pending_approvals.length === 0) terminalWithoutPending = true;
    }
  });
  await page.route('**/api/approvals/*', async route => {
    expect(route.request().method()).toBe('POST');
    decisionPosted = true;
    writes.push(route.request().postDataJSON());
    // The real server commits, resumes and consumes approval before this ACK
    // reaches the card. No native response is fabricated by the browser.
    const response = await route.fetch();
    expect(response.status()).toBe(200);
    await gate;
    return route.fulfill({ response });
  });
  try {
    await page.goto(`/workspaces/${workspace}/studio`);
    // no separate Composition step. The profile is the client's recorded choice; the build card offers it, and this
    // journey records it through the same route before the designer asks to build.
    await expect(page.getByRole('heading', { name: 'Composition check' })).toHaveCount(0);
    const chosen = await request.put(`${base}/api/workspaces/${workspace}/composition/profile`,
      { headers: { Authorization: `Bearer ${token}` }, data: { profile: 'act', expected_revision: 0 } });
    expect(chosen.ok()).toBe(true);
    const status = await request.get(`${base}/api/workspaces/${workspace}/status`, { headers: { Authorization: `Bearer ${token}` } });
    expect((await status.json()).spec_ref ?? null).toBeNull();
    await page.getByRole('textbox', { name: 'Message your designer' }).fill('Build this reviewed proposal');
    await page.getByRole('button', { name: 'Send', exact: true }).click();
    await expect(page.getByRole('button', { name: 'Approve and build', exact: true })).toBeVisible();
    // Bring the compact decision card into the scrollable conversation viewport,
    // including its controls rather than accepting content behind the composer.
    await page.getByLabel('Approval request').scrollIntoViewIfNeeded();
    await page.screenshot({ path: info.outputPath('native-studio-build-approval.png'), fullPage: true });
    await expect(page.getByLabel('Approval request')).not.toContainText(/build_manifest_hash|client_id|subject_id|tenant_id|spec_hash/);
    await expect(page.getByLabel('Approval request').getByRole('heading', { name: 'Build your agent', exact: true })).toBeVisible();
    await expect(page.getByLabel('Approval request')).toContainText('This one approval covers building your agent and testing it');
    // D19: Simple view names the model in words; the raw id is Advanced's.
    await expect(page.getByLabel('Approval request')).toContainText('Claude Opus 5.5');
    await expect(page.getByLabel('Approval request')).not.toContainText('anthropic:claude-opus-4-6');
    const allowBounds = await page.getByRole('button', { name: 'Approve and build', exact: true }).boundingBox();
    const composerBounds = await page.getByRole('textbox', { name: 'Message your designer' }).boundingBox();
    expect(allowBounds!.y + allowBounds!.height).toBeLessThanOrEqual(composerBounds!.y);
    await page.getByRole('button', { name: 'Approve and build', exact: true }).click();
    await expect.poll(() => terminalWithoutPending, { timeout: 15_000 }).toBe(true);
    await expect(page.getByRole('button', { name: 'Approve and build', exact: true })).toHaveCount(0);
    // The page claims no decision before the host's acknowledgement reaches it: no acknowledged (status) line. P59: the history
    // may already show the host's own record of the committed decision, read back from the transcript, not made up by the page.
    await expect(page.locator('.build-card-record')).toHaveCount(1);
    await expect(page.getByRole('status').filter({ hasText: /^You approved .+\.$/ })).toHaveCount(0);
    release();
    // Only the acknowledgement makes the status line; the record then keeps its facts without saying it again.
    await expect(page.getByRole('status').filter({ hasText: /^You approved building your agent\.$/ })).toHaveCount(1);
    await expect(page.getByText(/^You approved .+\.$/)).toHaveCount(1);
    await expect(page.getByText('You approved building your agent.', { exact: true })).toHaveCount(1);
    await expect(page.getByText(/build_manifest_hash|client_id|subject_id|tenant_id|spec_hash/)).toHaveCount(0);
    await expect(page.getByText('Native build complete.', { exact: true })).toHaveCount(1);
    expect(writes).toEqual([{ decision: 'approve', revision: expect.any(Number) }]);
    const built = await request.get(`${base}/api/workspaces/${workspace}/status`, { headers: { Authorization: `Bearer ${token}` } });
    expect((await built.json()).spec_ref?.spec_hash).toEqual(expect.any(String));
  } finally { release(); }
});
