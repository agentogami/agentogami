import { expect, test } from '@playwright/test';
import { journeyHost, WS } from './journey-fixtures';

/** A key saved on its card: the page stops asking for it at once (no reload), and a check that works says so. The host here answers as
 * the real one does: a saved key that was not tested yet is still a pending source, marked `saved`; a passed test resolves it. */
test('after the key is saved the strip and the dock stop asking for it, and a working check says so', async ({ page }) => {
  const state = await journeyHost(page, 'key');
  const source = { key: 'shop-key', kind: 'connection', state: 'pending', service: 'Shop', saved: false };
  state.review = { ...state.review, sources: [source] };
  let stored: Record<string, unknown> | null = null;
  await page.route(/\/api\/credentials(?:\/|$)/, route => {
    const request = route.request(), path = new URL(request.url()).pathname;
    if (request.method() === 'PUT') {
      stored = { ref: 'shop-key', kind: 'http', revision: 0, key_id: 'v1', verified_read_only_at: null, destination: null };
      state.review = { ...state.review, sources: [{ ...source, saved: true }] };
      return route.fulfill({ status: 204 });
    }
    if (path.endsWith('/test')) {
      state.review = { ...state.review, sources: [{ ...source, state: 'resolved' }] };
      return route.fulfill({ json: { ok: true, error: null } });
    }
    if (path === '/api/credentials') return route.fulfill({ json: { credentials: stored ? [stored] : [] } });
    return route.fulfill({ json: {} });
  });

  await page.goto(`/workspaces/${WS}/agent/design`);
  const strip = page.getByRole('region', { name: 'Where things stand' });
  const dock = page.getByRole('navigation', { name: 'Needs you' });
  const card = page.getByLabel('Write-only credential card');
  await expect(strip).toContainText('It needs the key for Shop', { timeout: 15_000 });
  await expect(dock.getByRole('link', { name: 'Add the key for Shop' })).toBeVisible();

  await card.getByLabel('Your key').fill('synthetic-saved-key');
  await card.getByRole('button', { name: 'Save the key' }).click();
  await expect(card.getByText('The key is saved.', { exact: true })).toBeVisible();
  await expect(strip).not.toContainText('It needs the key');
  await expect(strip.getByRole('link', { name: 'Add the key' })).toHaveCount(0);
  await expect(dock.getByRole('link', { name: 'Add the key for Shop' })).toHaveCount(0);
  await expect(card.getByRole('button', { name: 'Skip Shop' })).toBeVisible();   // saved is not tested: Skip is still offered

  await card.getByRole('button', { name: 'Check it works', exact: true }).click();
  await expect(card.getByRole('status').filter({ hasText: 'It works: the system answered.' })).toBeVisible();
  await expect(card.getByRole('button', { name: 'Skip Shop' })).toHaveCount(0);   // the passed test is read at once
  await expect(strip).not.toContainText('It needs the key');
});
