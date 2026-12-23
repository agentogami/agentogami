import { expect, test } from '@playwright/test';
import { viewStorageKey } from '../src/store/viewKey';

test('T05.24 native Home: the card\'s click opens exactly one real first design message, and the named measured card reloads', async ({ page, request }, info) => {
  const base = process.env.HOME_NATIVE_BASE!;
  const token = process.env.HOME_NATIVE_TOKEN!;
  expect(base).toMatch(/^http:\/\/127\.0\.0\.1:\d+$/);
  await page.addInitScript(value => localStorage.setItem('agentogami_token', value), token);
  await page.route('**/v1/**', route => {
    expect(route.request().method()).toBe('GET');
    return route.fulfill({ json: { pending: [], agents: [], workspaces: [], choices: [] } });
  });
  let creations = 0;
  const starts: { input: string; request_key: string }[] = [];
  page.on('request', value => {
    if (value.method() === 'POST' && new URL(value.url()).pathname === '/api/workspaces') creations++;
    if (value.method() === 'POST' && /\/api\/sessions\/.+\/runs$/.test(value.url())) starts.push(value.postDataJSON());
  });
  // Slice 7: Home is one box; the old build address lands there. Visits, reloads and examples create nothing.
  for (const path of ['/', '/new']) {
    await page.goto(path);
    for (let count = 0; count < 3; count++) {
      await expect(page.getByRole('textbox', { name: 'Talk to Brain' })).toBeVisible();
      await expect(page.locator('.studio-pane-title')).toHaveCount(0);   // Home has no Studio pane title (it said "Your designer", now "Brain")
      await page.reload();
    }
  }
  expect(creations).toBe(0); expect(starts).toEqual([]);
  const box = page.getByRole('textbox', { name: 'Talk to Brain' });
  for (const name of ['FAQ assistant', 'Website knowledge assistant', 'WooCommerce support assistant']) {
    await box.fill('');
    await page.getByRole('group', { name: 'Examples' }).getByRole('button', { name, exact: true }).click();
    await expect(box).not.toHaveValue('');
  }
  expect(creations).toBe(0); expect(starts).toEqual([]);
  // The brain answers at Home with a start_build card; only the person's click on it makes the agent and sends the brief.
  await box.fill('Design a named FAQ helper from my own notes.');
  await page.getByRole('button', { name: 'Ask Brain', exact: true }).click();
  const offer = page.getByRole('button', { name: 'Build my FAQ helper', exact: true });
  await expect(offer).toBeVisible({ timeout: 15_000 });
  expect(creations, 'the brain\'s turn and its card made nothing').toBe(0); expect(starts).toEqual([]);
  await offer.dblclick();
  await expect(page.getByText('Let us design your FAQ helper.', { exact: true })).toHaveCount(1);
  expect(creations).toBe(1);
  expect(starts).toEqual([{ input: 'Design a named FAQ helper from my own notes.', request_key: expect.any(String) }]);
  const runId = new URL(page.url()).searchParams.get('brain_run')!;
  // The reply is on screen before the host settles the run's usage; wait for the saved terminal state.
  let result: { status: string; usage: { settled: { amount: number; currency: string } } } | undefined;
  await expect.poll(async () => {
    const response = await request.get(`${base}/api/runs/${encodeURIComponent(runId)}`, { headers: { Authorization: `Bearer ${token}` } });
    expect(response.ok()).toBe(true);
    result = await response.json();
    return result!.status;
  }, { timeout: 15_000 }).toBe('completed');
  result = result!;
  expect(result.usage.settled.amount).toBeGreaterThan(0);
  // a3046784: money in two decimals, "<$0.01" for a positive sum under one cent (micro-units: 10,000 is one cent).
  expect(result.usage.settled.currency).toBe('USD');
  const settled = result.usage.settled.amount;
  const expectedSpend = `${settled < 10_000 ? '<$0.01' : `$${(settled / 1_000_000).toFixed(2)}`} spent`;
  await page.getByRole('link', { name: 'Agents', exact: true }).first().click();
  const card = page.getByRole('region', { name: 'New agent', exact: true });
  await expect(card.getByText('Draft', { exact: true })).toBeVisible();
  await expect(card.getByText(/ spent$/)).toHaveCount(0);                    // U4: Simple view shows no spend figure
  // This person now chooses Advanced, where the owner reads the spend.
  await page.evaluate(([key]) => localStorage.setItem(key, 'advanced'), [viewStorageKey(token)]);
  await page.reload();
  await expect(card.getByText(expectedSpend, { exact: true })).toBeVisible();
  await page.getByRole('button', { name: 'Rename New agent', exact: true }).click();
  await page.getByRole('textbox', { name: 'Agent name', exact: true }).fill('Returns helper');
  await page.getByRole('button', { name: 'Save name', exact: true }).click();
  await expect(page.getByRole('region', { name: 'Returns helper', exact: true })).toBeVisible();
  await page.reload();
  const named = page.getByRole('region', { name: 'Returns helper', exact: true });
  await expect(named.getByText(expectedSpend, { exact: true })).toBeVisible();
  expect(await page.locator('body').innerText()).not.toMatch(/ws_[0-9a-f]{12}|run_[0-9a-f]+|spec_hash/);
  expect(creations).toBe(1); expect(starts).toHaveLength(1);
  await named.scrollIntoViewIfNeeded();
  await page.screenshot({ path: info.outputPath('native-named-home.png'), fullPage: true });
});
