import { expect, test, type APIRequestContext, type Page } from '@playwright/test';

//  / spec B7: billing journeys against the REAL host (billing-real.playwright.config.ts): the Studio's own pages, the platform's own
// /api/billing routes, Postgres, and billingkit's in-memory Stripe. Nothing is mocked in the browser except the address of Stripe's
// hosted checkout (no DNS for it here). The customer's side of Stripe (paying a Checkout session, spending credits) is the backend's test
// hook (tests_e2e/serve_offline.py, billing mode). Each journey has a person of its own (an account of its own), so none depends on another.
const TOKENS = {
  free: 'akt-e2e-bill-free-3a9c1e7b5d2f4086b1c3d5e7f9a1b3c5',
  pro: 'akt-e2e-bill-pro-7b5d2f4086b1c3d5e7f9a1b3c53a9c1e',
  drain: 'akt-e2e-bill-drain-5d2f4086b1c3d5e7f9a1b3c53a9c1e7b',
  boss: 'akt-e2e-bill-boss-2f4086b1c3d5e7f9a1b3c53a9c1e7b5d',   // an operator of the deployment's own account
  other: 'akt-e2e-owner-6f1c0e9d2b7a4c58a1e3f0b9d7c6e5a4',       // a client user of the older tests: not an operator
};
const hook = (path: string) => `http://127.0.0.1:${process.env.AGENTOGAMI_E2E_HOOK_PORT}/_test/billing/${path}`;
const bearer = (token: string) => ({ Authorization: `Bearer ${token}` });

async function signedIn(page: Page, token: string) {
  page.on('dialog', dialog => { throw new Error(`unexpected browser dialog: ${dialog.message()}`); });
  await page.addInitScript(value => { try { localStorage.setItem('agentogami_token', value); } catch { /* the page asks for a token */ } }, token);
}
async function hookJson(request: APIRequestContext, method: 'get' | 'post', path: string, data?: unknown) {
  const response = await request[method](hook(path), method === 'post' ? { data: data ?? {} } : {});
  expect(response.status(), await response.text()).toBe(200);
  return response.json();
}

test('FREE a new signed-in person is on Free with 10,000 one-time credits and no monthly allowance', async ({ page }) => {
  await signedIn(page, TOKENS.free);
  await page.goto('/settings/billing');
  await expect(page.getByRole('heading', { name: 'Plan and billing', level: 1 })).toBeVisible();
  await expect(page.getByRole('region', { name: 'Plan' })).toContainText('Free');
  await expect(page.getByRole('region', { name: 'Monthly credits' })).toContainText('0 of 0');
  await expect(page.getByRole('region', { name: 'One-time credits' })).toContainText('10,000');
  await expect(page.getByRole('region', { name: 'One-time credits' })).toContainText('never renewed');
});

test('SUBSCRIBE Pro: the pricing page sends the person to Stripe, paying there makes them Pro with 45,000 credits', async ({ page, request }) => {
  await signedIn(page, TOKENS.pro);
  // the address of Stripe's hosted page: the real host's reply is followed, only the DNS-less page is stood in for
  await page.route('https://checkout.stripe.test/**', route => route.fulfill({ contentType: 'text/html', body: '<!doctype html><title>Stripe</title><h1>Stripe test page</h1>' }));
  await page.goto('/pricing');
  await page.getByRole('region', { name: 'Pro', exact: true }).getByRole('button', { name: 'Subscribe to Pro' }).click();
  await expect(page.getByRole('heading', { name: 'Stripe test page' })).toBeVisible();
  expect(page.url()).toContain('https://checkout.stripe.test/pay/');
  // the customer pays, Stripe sends its webhooks (the backend hook plays that side), Stripe sends the person back
  const paid = await hookJson(request, 'post', 'complete-checkout');
  expect(paid.status).toBe('complete');
  await page.goto(`/billing/success?session_id=${paid.session_id}`);
  await expect(page.getByRole('heading', { name: 'Payment confirmed' })).toBeVisible();
  await expect(page.getByRole('status').filter({ hasText: 'You are on Pro' })).toBeVisible();
  await page.goto('/settings/billing');
  await expect(page.getByRole('region', { name: 'Plan' })).toContainText('Pro');
  await expect(page.getByRole('region', { name: 'Monthly credits' })).toContainText('45,000');
  expect(await hookJson(request, 'get', 'status?tenant=bill-pro')).toMatchObject({ plan: 'pro' });
});

test('ADMIN an operator opens the Billing area: every tab, and the Black Friday draft is not running', async ({ page }) => {
  await signedIn(page, TOKENS.boss);
  await page.goto('/admin/billing/overview');
  const tabs = page.getByRole('tablist', { name: 'Billing sections' });
  await expect(tabs.getByRole('tab')).toHaveText(['Overview', 'Settings', 'Campaigns', 'Affiliates', 'Commissions', 'Payouts']);
  await expect(page.getByRole('heading', { name: 'Affiliate program' })).toBeVisible();
  await tabs.getByRole('tab', { name: 'Campaigns' }).click();
  await expect(page).toHaveURL(/\/admin\/billing\/campaigns$/);
  const row = page.getByRole('table', { name: 'Campaigns' }).getByRole('row').filter({ hasText: 'Black Friday 2026' });
  await expect(row).toBeVisible();
  await expect(row).toContainText('Switched off');
  await expect(row).not.toContainText('Live');
});

test('NON-ADMIN a person who is not an operator gets no admin billing: the API answers 404 and the Studio has no such section', async ({ page, request, baseURL }) => {
  for (const token of [TOKENS.free, TOKENS.other]) {
    const answer = await request.get(`${baseURL}/api/billing/admin/summary`, { headers: bearer(token) });
    expect(answer.status()).toBe(404);
  }
  expect((await request.get(`${baseURL}/api/billing/admin/summary`, { headers: bearer(TOKENS.boss) })).status()).toBe(200);   // the same route, for the operator
  await signedIn(page, TOKENS.free);
  await page.goto('/admin/billing/overview');
  await expect(page.getByRole('alert').filter({ hasText: /Operator access/i })).toBeVisible();
  await expect(page.getByRole('tablist', { name: 'Billing sections' })).toHaveCount(0);
});

test('OUT OF CREDITS a person with nothing left who starts a brief gets the upgrade dialog', async ({ page, request }) => {
  await signedIn(page, TOKENS.drain);
  // a new account is given its one-time 10,000 credits at its first contact with the host, so a person is drained only AFTER
  // that contact (opening the billing page is one). Draining an account the host has never seen is followed by the welcome grant at
  // the first start, and that start is rightly admitted.
  await page.goto('/settings/billing');
  await expect(page.getByRole('region', { name: 'One-time credits' })).toContainText('10,000');
  expect((await hookJson(request, 'post', 'drain', { tenant: 'bill-drain' })).available).toBe(0);
  await page.goto('/');
  await page.getByRole('textbox', { name: 'Talk to your designer' }).fill('How is my bakery agent doing?');
  await page.getByRole('button', { name: 'Ask the brain' }).click();
  const dialog = page.getByRole('dialog', { name: 'You are out of credits' });
  await expect(dialog).toBeVisible();
  await expect(dialog.getByRole('button', { name: 'See plans' })).toBeVisible();
  expect((await hookJson(request, 'get', 'status?tenant=bill-drain')).available, 'the refused start granted nothing, the welcome grant is given once').toBe(0);
  await dialog.getByRole('button', { name: 'See plans' }).click();
  await expect(page).toHaveURL(/\/pricing$/);
});
