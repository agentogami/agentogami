import { expect, test } from '@playwright/test';

/**  (amends ): there is no separate purpose card. The client confirms once, on the build card, so the Design
 * tab shows no "Understanding your agent" question and the page records no purpose answer. The purpose route and its card
 * component stay in the code until the backend is retired; nothing in the flow reaches them. */
test(' the design tab has no separate purpose card and writes no purpose answer', async ({ page, request }, info) => {
  const workspace = process.env.PURPOSE_NATIVE_WORKSPACE!;
  const base = process.env.PURPOSE_NATIVE_BASE!;
  const token = process.env.PURPOSE_NATIVE_TOKEN!;
  await page.addInitScript(value => localStorage.setItem('agentogami_token', value), token);
  await page.route('**/v1/**', route => {
    expect(route.request().method()).toBe('GET');
    return route.fulfill({ json: { pending: [], agents: [], workspaces: [], choices: [], tools: [], secrets: [], diffs: [] } });
  });
  const writes: { path: string; body: unknown }[] = [];
  page.on('request', value => {
    if (value.method() === 'POST' || value.method() === 'PUT') writes.push({ path: new URL(value.url()).pathname, body: value.postDataJSON() });
  });
  await page.goto(`/workspaces/${workspace}/agent/design`);
  await expect(page.getByRole('textbox', { name: 'Message your designer' })).toBeVisible();
  await expect(page.getByRole('region', { name: 'Where things stand' })).toBeVisible();   // slice 2: the strip in place of the review panel
  await expect(page.getByRole('region', { name: 'Understanding your agent' })).toHaveCount(0);
  await expect(page.getByRole('button', { name: 'Yes, that’s right' })).toHaveCount(0);
  await expect(page.getByText('I want to correct this')).toHaveCount(0);
  await page.reload();
  await expect(page.getByRole('textbox', { name: 'Message your designer' })).toBeVisible();
  await expect(page.getByRole('region', { name: 'Understanding your agent' })).toHaveCount(0);
  // the retained route still answers the host's own record, and the page never wrote to it
  const persisted = await request.get(`${base}/api/workspaces/${workspace}/purpose`, { headers: { Authorization: `Bearer ${token}` } });
  expect(persisted.ok()).toBe(true);
  expect((await persisted.json()).confirmed).toBe(false);
  expect(writes).toEqual([]);
  await page.screenshot({ path: info.outputPath('no-purpose-card.png'), fullPage: true });
});
