/** a key pasted into the design chat. The host kept the message with a reference where the key was; the card under it says
 * the key is in the person's vault and the designer never sees it, and offers Use (for a connection the designer asked for) and
 * Delete. The key's value never reaches the browser again: the card only names the reference. */
import { expect, test, type Page } from '@playwright/test';
import { persian, PHONE, shotOf } from './e2e-b-lib';

const CK = 'pasted_49576801f3b59903';
const CS = 'pasted_07abe433e280080b';
const kept = (hello: string, tail: string) =>
  `${hello} [key stored: WooCommerce consumer key, ref ${CK}] / [key stored: WooCommerce consumer secret, ref ${CS}] ${tail}`;
const needs = [{ service: 'WooCommerce consumer key', ref: 'shop_ck', kind: 'http', scope: 'Read orders' },
  { service: 'WooCommerce consumer secret', ref: 'shop_cs', kind: 'http', scope: 'Read orders' }];

async function host(page: Page, message: string, withNeeds = true) {
  const calls: { method: string; path: string; body: string }[] = [];
  let pending = [CK, CS];
  await page.route(/\/api\/credentials(?:\/|$)/, route => {
    const request = route.request(); const path = new URL(request.url()).pathname;
    calls.push({ method: request.method(), path, body: request.postData() ?? '' });
    if (path === '/api/credentials/pasted') return route.fulfill({ json: { pasted: pending.map(ref => ({ ref, revision: 0, stored_at: '2026-11-29T08:00:00Z' })) } });
    if (path === '/api/credentials') return route.fulfill({ json: { credentials: [] } });
    const ref = path.split('/')[3];
    if (request.method() === 'POST' && path.endsWith('/use') || request.method() === 'DELETE') {
      pending = pending.filter(item => item !== ref); return route.fulfill({ status: 204 });
    }
    return route.fulfill({ status: 404, json: {} });
  });
  await page.addInitScript(([text, list]) => {
    const w = window as unknown as { keptMessage: string; keyNeeds: unknown };
    w.keptMessage = text as string; w.keyNeeds = list;
  }, [message, withNeeds ? needs : []] as const);
  return calls;
}

test('a key pasted into the design chat is in the vault: the person uses one for a connection and deletes the other', async ({ page }) => {
  const calls = await host(page, kept('Here is our shop key:', 'please connect.'));
  await page.goto('/e2e/designer-cards.html?card=pastedkey');
  const cards = page.getByRole('region', { name: 'Key stored safely' });
  await expect(cards).toHaveCount(2);
  await expect(cards.first()).toContainText('I hid that key from the conversation and stored it in your vault. The designer never sees it.');
  await expect(cards.first()).toContainText('WooCommerce consumer key');
  await shotOf(page.locator('main'), 'pasted-key-en');
  await cards.first().getByRole('button', { name: 'Use it' }).click();
  await expect(cards.first()).toContainText('Stored as the key for WooCommerce consumer key.');
  const use = calls.find(call => call.method === 'POST')!;
  expect(use.path).toBe(`/api/credentials/${CK}/use`);
  expect(JSON.parse(use.body)).toEqual({ ref: 'shop_ck', expected_revision: null });
  await cards.nth(1).getByRole('button', { name: 'Delete it' }).click();
  await expect(cards.nth(1)).toContainText('This key is no longer waiting in your vault.');
  expect(calls.some(call => call.method === 'DELETE' && call.path === `/api/credentials/${CS}`)).toBe(true);
  await shotOf(page.locator('main'), 'pasted-key-en-after');
});

test('before the designer asks for the key the card says so, and offers only Delete', async ({ page }) => {
  await host(page, kept('My key:', ''), false);
  await page.goto('/e2e/designer-cards.html?card=pastedkey');
  const card = page.getByRole('region', { name: 'Key stored safely' }).first();
  await expect(card).toContainText('When the designer asks for this key, you can choose it here.');
  await expect(card.getByRole('button', { name: 'Use it' })).toHaveCount(0);
  await expect(card.getByRole('button', { name: 'Delete it' })).toBeVisible();
  // the message shows the key's kind in words, never the reference the host uses
  // (each reference is a bidi isolate, so a Latin kind keeps its place in a Persian sentence)
  await expect(page.getByRole('region', { name: 'Your message' })).toContainText('[key stored: \u2068WooCommerce consumer key\u2069]');
  await expect(page.getByRole('region', { name: 'Your message' })).not.toContainText('pasted_');
  await page.evaluate(() => { document.documentElement.dataset.theme = 'dark'; });
  await shotOf(page.locator('main'), 'pasted-key-en-dark-no-card-yet');
});

test('each key card offers first the connection named like it', async ({ page }) => {
  await host(page, kept('Keys:', ''));
  await page.goto('/e2e/designer-cards.html?card=pastedkey');
  const cards = page.getByRole('region', { name: 'Key stored safely' });
  await expect(cards.nth(0).getByLabel('Use it for')).toHaveValue('shop_ck');
  await expect(cards.nth(1).getByLabel('Use it for')).toHaveValue('shop_cs');
});

test('in Persian at phone width the card reads right to left around the key reference', async ({ page }) => {
  await page.setViewportSize(PHONE);
  await persian(page);
  await host(page, kept('سلام، کلید فروشگاه ما:', 'لطفا وصل کن'));
  await page.goto('/e2e/designer-cards.html?card=pastedkey&lang=fa');
  const card = page.getByRole('region', { name: 'کلید با امنیت ذخیره شد' }).first();
  await expect(card).toContainText('طراح هرگز آن را نمی‌بیند');
  await expect(card.getByRole('button', { name: 'استفاده کن' })).toBeVisible();
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true);
  await shotOf(page.locator('main'), 'pasted-key-fa-390');
});
