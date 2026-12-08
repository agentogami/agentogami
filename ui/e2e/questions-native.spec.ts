import { expect, test } from '@playwright/test';

test('native admitted answer survives a lost POST response and source-page reload', async ({ page }) => {
  const base = process.env.QUESTION_NATIVE_BASE!;
  const source = process.env.QUESTION_NATIVE_SOURCE!;
  const token = process.env.QUESTION_NATIVE_TOKEN!;
  expect(base).toMatch(/^http:\/\/127\.0\.0\.1:\d+$/);
  expect(source).toBeTruthy();
  let successor = '';
  const posts: unknown[] = [];
  const results: string[] = [];
  await page.addInitScript(value => localStorage.setItem('agentogami_token', value), token);
  // Peripheral legacy chrome is outside this journey. Every native call goes
  // through the real API and Postgres; only the admitted POST's reply is lost.
  await page.route('**/v1/**', route => route.fulfill({ json: { pending: [], agents: [], workspaces: [], choices: [] } }));
  await page.route(/\/api\/(runs|sessions)\//, async route => {
    const request = route.request();
    const path = new URL(request.url()).pathname;
    const response = await route.fetch({ url: base + path });
    expect(response.ok()).toBe(true);
    if (request.method() === 'POST') {
      posts.push(request.postDataJSON());
      expect(response.status()).toBe(202);
      successor = (await response.json()).run_id;
      await route.abort('failed');
      return;
    }
    if (path === `/api/runs/${successor}`) results.push(path);
    await route.fulfill({ response });
  });
  await page.goto(`/e2e/questions.html?run=${source}`);
  await page.getByLabel('Something else', { exact: true }).fill('Keep this exact answer 🌍');
  await page.getByRole('button', { name: 'Send answer', exact: true }).click();
  await expect(page.getByRole('alert')).toContainText('Answer not confirmed');
  expect(successor).toBeTruthy();
  await expect(page).toHaveURL(new RegExp(`run=${source}`));
  await page.reload();
  await expect(page.getByRole('button', { name: 'Open continued conversation', exact: true })).toBeVisible();
  await expect(page.getByLabel('Something else', { exact: true })).toHaveCount(0);
  await page.getByRole('button', { name: 'Open continued conversation', exact: true }).click();
  await expect(page).toHaveURL(new RegExp(`run=${successor}`));
  await expect(page.getByText('Native recovered answer.', { exact: true })).toBeVisible();
  await expect(page.getByText('Saved', { exact: true })).toBeVisible();
  expect(results.length).toBeGreaterThan(0);
  await page.reload();
  await expect(page.getByText('Native recovered answer.', { exact: true })).toBeVisible();
  expect(posts).toEqual([{ input: 'Keep this exact answer 🌍', request_key: `question:${source}`, mode: 'chat' }]);
});
