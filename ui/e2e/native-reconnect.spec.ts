import { expect, test } from '@playwright/test';
import { viewAs } from './view-as';

// Quick win 4 (UI review 2026-11-29): the Chat | Work switch is an Advanced-view control, so these journeys start in Advanced.
test.beforeEach(async ({ page }) => { await viewAs(page, 'advanced'); });

test('T05.35 native slow-tool Stop survives reload until the real worker terminal commit', async ({ page, request }, info) => {
  const base = process.env.STUDIO_NATIVE_BASE!;
  const workspace = process.env.STUDIO_NATIVE_WORKSPACE!;
  const token = process.env.STUDIO_NATIVE_TOKEN!;
  expect(base).toMatch(/^http:\/\/127\.0\.0\.1:\d+$/);
  const headers = { Authorization: `Bearer ${token}` };
  await page.addInitScript(value => localStorage.setItem('agentogami_token', value), token);
  await page.route('**/v1/**', route => {
    expect(route.request().method()).toBe('GET');
    return route.fulfill({ json: { pending: [], agents: [], workspaces: [], choices: [] } });
  });
  const writes: string[] = [];
  const streams: URL[] = [];
  page.on('request', value => {
    const url = new URL(value.url());
    if (url.pathname.startsWith('/api/') && value.method() !== 'GET') writes.push(`${value.method()} ${url.pathname}`);
    if (/\/api\/runs\/.+\/events$/.test(url.pathname)) streams.push(url);
  });
  await page.goto(`/workspaces/${workspace}/agent/design`);
  await page.getByRole('button', { name: 'Chat', exact: true }).click();
  const box = page.getByRole('textbox', { name: 'Message your designer' });
  await box.fill('Check this draft slowly');
  await page.getByRole('button', { name: 'Send', exact: true }).click();
  await expect.poll(async () => (await (await request.get(`${base}/_test/state`)).json()).entered).toBe(true);
  // A separate host selection affects the next run, never this admitted Chat.
  const selection = await request.put(`${base}/api/workspaces/${workspace}/sessions/brain:${workspace}/mode`, {
    headers, data: { selected_mode: 'work' },
  });
  expect(selection.status()).toBe(200);
  await page.getByRole('button', { name: 'Stop', exact: true }).click();
  await expect(page.getByRole('button', { name: 'Stopping', exact: true })).toBeDisabled();
  await expect.poll(async () => (await (await request.get(`${base}/_test/state`)).json()).runs).toEqual([
    { status: 'running', cancel_requested: true, mode: 'chat' },
  ]);
  const before = writes.slice();
  const streamCount = streams.length;
  await page.reload();
  await expect(page.getByRole('button', { name: 'Work', exact: true })).toHaveAttribute('aria-pressed', 'true');
  await expect(page.getByRole('button', { name: 'Stopping', exact: true })).toBeDisabled();
  await expect.poll(() => streams.length).toBeGreaterThan(streamCount);
  expect(streams.at(-1)!.searchParams.get('after_seq')).toBe('0');
  await expect(page.getByText('Stopped by you', { exact: true })).toHaveCount(0);
  expect(writes).toEqual(before);
  expect((await (await request.get(`${base}/_test/state`)).json()).requests).toBe(1);
  await page.screenshot({ path: info.outputPath('native-stopping-reloaded.png'), fullPage: true });
  expect((await request.post(`${base}/_test/release-tool`)).ok()).toBe(true);
  await expect(page.getByText('Stopped by you', { exact: true })).toBeVisible();
  await expect(page.getByRole('button', { name: 'Stopping', exact: true })).toHaveCount(0);
  await expect(page.getByText('Saved', { exact: true })).toBeVisible();
  expect(writes).toEqual(before);
  await page.reload();
  await expect(page.getByText('Stopped by you', { exact: true })).toBeVisible();
  await expect(page.getByRole('button', { name: 'Stopping', exact: true })).toHaveCount(0);
  expect(writes).toEqual(before);
});
