import { expect, test, type Page } from '@playwright/test';
import { mkdirSync } from 'node:fs';
import { catalog, host, offersWith, proStatus, statusOf, type Host, type RefusalShape } from './billing-fixtures';

//  / spec B7: the billing screens of the Studio. MOCKED BACKEND: every /api/billing/* call is answered by page.route in
// billing-fixtures.ts (billingkit 0.2.0 shapes, the platform's 402 body). Nothing here reaches a real host or Stripe; the integration
// journeys against the wired backend are a later step. Each journey runs in dark (the default) and light where it shows a screen.
const EVIDENCE = process.env.BILLING_EVIDENCE_DIR ?? '../build/billing-studio-evidence/shots';
mkdirSync(EVIDENCE, { recursive: true });
const calls = (state: Host, method: string, path: string) => state.calls.filter(call => call.method === method && call.path === path);
const plan = (page: Page, name: string) => page.getByRole('region', { name, exact: true });
const period = (page: Page, name: string) => page.getByRole('group', { name: 'Billing period' }).getByRole('button', { name });
async function useTheme(page: Page, theme: 'light' | 'dark') {
  await page.addInitScript(value => { try { localStorage.setItem('agentogami_theme', value); } catch { /* the default */ } }, theme);
}
test.beforeEach(async ({ page }) => {
  // The design asks for no browser dialogs for confirmations: any alert, confirm or prompt fails the journey.
  page.on('dialog', dialog => { throw new Error(`unexpected browser dialog: ${dialog.message()}`); });
});

test('PRICING the monthly and annual toggle changes the prices, and a live campaign shows struck-through and first-payment prices with its end time', async ({ page }) => {
  await host(page);
  await page.goto('/pricing');
  await expect(page.getByRole('heading', { name: 'Pricing', level: 1 })).toBeVisible();
  // the banner names the campaign and says when it ends
  const banner = page.getByRole('region', { name: 'Offer: Black Friday' });
  await expect(banner).toContainText('Our biggest sale of the year');
  await expect(banner).toContainText(/Ends .*2026/);
  // monthly: 30% off the first payment of Pro ($49 -> $34.30), the regular price struck through
  await expect(period(page, 'Monthly')).toHaveAttribute('aria-pressed', 'true');
  const pro = plan(page, 'Pro');
  await expect(pro.locator('s')).toContainText('$49');
  await expect(pro.getByText('$34.30', { exact: true })).toBeVisible();
  await expect(pro.getByText('30% off')).toBeVisible();
  await expect(pro).toContainText('Then $49 per month');
  await expect(pro).toContainText('3 live agents');
  await expect(plan(page, 'Free')).toContainText('10,000 credits once, free');   // 
  await expect(plan(page, 'Free')).not.toContainText('each month');
  // annual: "Yearly · 2 months free"; 40% off the first payment of $490 -> $294.00
  await period(page, 'Yearly · 2 months free').click();
  await expect(period(page, 'Yearly · 2 months free')).toHaveAttribute('aria-pressed', 'true');
  await expect(page).toHaveURL(/interval=year/);
  await expect(pro.locator('s')).toContainText('$490');
  await expect(pro.getByText('$294.00', { exact: true })).toBeVisible();
  await expect(pro.getByText('40% off')).toBeVisible();
  await expect(pro).toContainText('Then $490 per year');
  // the packs
  await expect(page.getByRole('heading', { name: 'One-time credits', level: 2, exact: true })).toBeVisible();
  await expect(page.getByRole('region', { name: '20,000 credits' })).toBeVisible();
  await page.screenshot({ path: `${EVIDENCE}/pricing-annual-dark-1440.png`, fullPage: true });
});

test('PRICING without a campaign shows plain prices and no banner', async ({ page }) => {
  await host(page, { campaign: false });
  await page.goto('/pricing');
  await expect(plan(page, 'Pro').getByText('$49', { exact: true })).toBeVisible();
  await expect(plan(page, 'Pro').locator('s')).toHaveCount(0);
  await expect(page.getByRole('region', { name: /^Offer:/ })).toHaveCount(0);
});

test('PRICING subscribe sends plan, interval and referral to the checkout and the browser goes to the address it gets back (mocked Stripe)', async ({ page, baseURL }) => {
  const state = await host(page);
  await page.context().addCookies([{ name: 'ref', value: 'jane', url: baseURL! }]);
  await page.goto('/pricing');
  await period(page, 'Yearly · 2 months free').click();
  await plan(page, 'Max').getByRole('button', { name: 'Subscribe to Max' }).click();
  await expect(page.getByRole('heading', { name: 'Stripe test page' })).toBeVisible();
  expect(page.url()).toContain('/__stripe/checkout/cs_test');
  expect(calls(state, 'POST', '/checkout')).toHaveLength(1);
  expect(calls(state, 'POST', '/checkout')[0].body).toEqual({ plan: 'max', interval: 'year', referral: 'jane' });
});

test('PRICING a signed-out visitor is asked to sign in first, the choice is kept in the address, and the checkout starts after sign-in', async ({ page }) => {
  const state = await host(page, { signedIn: false, google: false });
  await page.goto('/pricing');
  await period(page, 'Yearly · 2 months free').click();
  await plan(page, 'Max').getByRole('button', { name: 'Subscribe to Max' }).click();
  await expect(page).toHaveURL(/plan=max/);
  await expect(page).toHaveURL(/interval=year/);
  expect(calls(state, 'POST', '/checkout')).toHaveLength(0);          // nothing is charged or started before sign-in
  const dialog = page.getByRole('dialog', { name: 'Sign in' });
  await expect(dialog).toBeVisible();
  await dialog.getByLabel('Token').fill('akt-fixture-token');
  await dialog.getByRole('button', { name: 'Save token' }).click();
  await expect(page.getByRole('heading', { name: 'Stripe test page' })).toBeVisible();
  expect(calls(state, 'POST', '/checkout')[0].body).toEqual({ plan: 'max', interval: 'year' });
});

test('SUCCESS the page after payment confirms the session with the host and shows the plan', async ({ page }) => {
  const state = await host(page, { status: proStatus() });
  await page.goto('/billing/success?session_id=cs_test_1');
  await expect(page.getByRole('heading', { name: 'Payment confirmed' })).toBeVisible();
  await expect(page.getByRole('status').filter({ hasText: 'You are on Pro' })).toBeVisible();
  expect(calls(state, 'POST', '/checkout/confirm')[0].body).toEqual({ session_id: 'cs_test_1' });
  await expect(page.getByRole('link', { name: 'Start building' })).toBeVisible();
  await page.goto('/billing/success');
  await expect(page.getByRole('heading', { name: 'This page needs a payment reference' })).toBeVisible();
});

test('SETTINGS plan, allowance, one-time credits and reset date; cancel is confirmed in the page, resume is one click', async ({ page }) => {
  const state = await host(page, { status: proStatus() });
  await page.goto('/settings/billing');
  await expect(page.getByRole('heading', { name: 'Plan and billing', level: 1 })).toBeVisible();
  await expect(page.getByRole('region', { name: 'Plan' })).toContainText('Pro');
  await expect(page.getByRole('region', { name: 'Plan' })).toContainText('Renews');
  const allowance = page.getByRole('region', { name: 'Monthly credits' });
  await expect(allowance).toContainText('36,000');
  await expect(allowance).toContainText('of 45,000 credits left');
  await expect(allowance).toContainText('Resets');
  await expect(page.getByRole('region', { name: 'One-time credits' })).toContainText('10,000');
  await page.screenshot({ path: `${EVIDENCE}/settings-dark-1440.png`, fullPage: true });
  // cancel asks in the page first
  await page.getByRole('button', { name: 'Cancel subscription' }).click();
  const ask = page.getByRole('group', { name: 'Cancel your subscription?' });
  await expect(ask).toContainText('You keep Pro until');
  expect(calls(state, 'POST', '/cancel')).toHaveLength(0);
  await expect(ask.getByRole('button', { name: 'Keep my plan' })).toBeFocused();   // the safe choice has focus
  await ask.getByRole('button', { name: 'Cancel subscription' }).click();
  await expect(page.getByRole('status').filter({ hasText: 'Your subscription ends on' })).toBeVisible();
  expect(calls(state, 'POST', '/cancel')).toHaveLength(1);
  await expect(page.getByRole('button', { name: 'Resume subscription' })).toBeVisible();
  await page.getByRole('button', { name: 'Resume subscription' }).click();
  await expect(page.getByRole('status').filter({ hasText: 'Your Pro subscription continues' })).toBeVisible();
  expect(calls(state, 'POST', '/resume')).toHaveLength(1);
});

test('SETTINGS a Free account shows its 10,000 one-time credits as given once and never renewed, and no monthly allowance', async ({ page }) => {
  await host(page, { status: statusOf() });
  await page.goto('/settings/billing');
  await expect(page.getByRole('region', { name: 'Plan' })).toContainText('Free');
  await expect(page.getByRole('region', { name: 'Monthly credits' })).toContainText('0 of 0 credits left');
  await expect(page.getByRole('region', { name: 'Monthly credits' })).not.toContainText('Resets');   // Free has nothing to reset
  await expect(page.getByRole('region', { name: 'Monthly credits' })).toContainText('start when you have a plan');
  const once = page.getByRole('region', { name: 'One-time credits' });
  await expect(once).toContainText('8,800');
  await expect(once).toContainText('Your 10,000 free credits are given once and are never renewed.');
  await expect(page.getByTestId('usage-notice')).toHaveCount(0);   // no allowance, so no "80% used" notice
});

test('SETTINGS at 80% of the monthly credits a notice says so, at 100% it says all are used, and below 80% there is none', async ({ page }) => {
  const used = (n: number) => proStatus().allowance && { ...proStatus(), allowance: { ...proStatus().allowance, used: n, remaining: 45000 - n } };
  await host(page, { status: proStatus() });
  await page.goto('/settings/billing');
  await expect(page.getByRole('heading', { name: 'Plan and billing', level: 1 })).toBeVisible();
  await expect(page.getByTestId('usage-notice')).toHaveCount(0);   // 9,000 of 45,000: 20%
  await host(page, { status: used(36_000) });                       // exactly 80%
  await page.goto('/settings/billing');
  const warning = page.getByTestId('usage-notice');
  await expect(warning).toContainText("You have used 80% of this month's credits");
  await expect(warning.getByRole('button', { name: 'Buy one-time credits' })).toBeVisible();
  await page.screenshot({ path: `${EVIDENCE}/settings-notice-80-dark.png`, fullPage: true });
  await host(page, { status: used(45_000) });
  await page.goto('/settings/billing');
  await expect(page.getByTestId('usage-notice')).toContainText("You have used all of this month's credits");
  // a Free account has no allowance; its notice follows the 10,000 one-time credits (what is left is `credits`). One-time credits are open to all.
  const nearly = statusOf({ credits: 1_000, available: 1_000 });   // 90% of 10,000 used
  await host(page, { status: nearly });
  await page.goto('/settings/billing');
  await expect(page.getByTestId('usage-notice').getByRole('button', { name: 'Buy one-time credits' })).toBeVisible();
  await host(page, { status: nearly, requireSubscription: true });   // the paid-only variant: upgrade instead
  await page.goto('/settings/billing');
  await expect(page.getByTestId('usage-notice').getByRole('link', { name: /Upgrade/ })).toBeVisible();
  await expect(page.getByTestId('usage-notice')).toContainText('You have used 90% of your free credits');
  await host(page, { status: statusOf({ credits: 0, available: 0 }) });
  await page.goto('/settings/billing');
  await expect(page.getByTestId('usage-notice')).toContainText('You have used all of your free credits');
  await host(page, { status: statusOf() });   // 8,800 left: 12% used, no notice
  await page.goto('/settings/billing');
  await expect(page.getByTestId('usage-notice')).toHaveCount(0);
});

test('SETTINGS buy credits picks a pack and goes to the payment page; Manage billing opens the portal; a free account is pointed to upgrade first', async ({ page }) => {
  const state = await host(page, { status: proStatus() });
  await page.goto('/settings/billing?buy=1');
  const panel = page.getByRole('region', { name: 'Buy one-time credits' });
  await expect(panel).toBeVisible();
  await expect(panel.locator('label').filter({ hasText: '20,000 credits' })).toContainText('$1.50 per 1,000 credits');   // 30 / 20000 * 1000
  await panel.getByLabel(/55,000 credits/).check();
  await panel.getByRole('button', { name: 'Continue to payment' }).click();
  await expect(page.getByRole('heading', { name: 'Stripe test page' })).toBeVisible();
  expect(calls(state, 'POST', '/credits/checkout')[0].body).toEqual({ pack: 'flex_55k' });
  await page.goBack();
  await page.getByRole('button', { name: 'Manage billing' }).click();
  await expect(page.getByRole('heading', { name: 'Stripe test page' })).toBeVisible();
  expect(calls(state, 'POST', '/portal')).toHaveLength(1);
});

test('SETTINGS a Free account can buy one-time credits from the panel (open to all)', async ({ page }) => {
  const state = await host(page, { status: statusOf() });
  await page.goto('/settings/billing');
  await expect(page.getByRole('link', { name: 'Upgrade' })).toBeVisible();
  await expect(page.getByRole('button', { name: 'Buy one-time credits' })).toBeEnabled();
  await expect(page.getByText('One-time credits are for paid plans. Upgrade first.')).toHaveCount(0);
  await page.getByRole('button', { name: 'Buy one-time credits' }).click();
  const panel = page.getByRole('region', { name: 'Buy one-time credits' });
  await expect(panel).toContainText('Valid for 12 months.');
  await panel.getByLabel(/20,000 credits/).check();
  await panel.getByRole('button', { name: 'Continue to payment' }).click();
  await expect(page.getByRole('heading', { name: 'Stripe test page' })).toBeVisible();
  expect(calls(state, 'POST', '/credits/checkout')[0].body).toEqual({ pack: 'flex_20k' });
});

test('SETTINGS with require_subscription a Free account is told to upgrade and cannot open the buy panel', async ({ page }) => {
  const free = await host(page, { status: statusOf(), requireSubscription: true });
  await page.goto('/settings/billing?buy=1');
  await expect(page.getByRole('link', { name: 'Upgrade' })).toBeVisible();
  await expect(page.getByRole('button', { name: 'Buy one-time credits' })).toBeDisabled();
  await expect(page.getByText('One-time credits are for paid plans. Upgrade first.')).toBeVisible();
  await expect(page.getByRole('region', { name: 'Buy one-time credits' })).toHaveCount(0);
  expect(calls(free, 'POST', '/credits/checkout')).toHaveLength(0);
});

const dialogWords: [string, string, string][] = [
  ['insufficient_credits', 'You are out of credits', 'Buy one-time credits'],
  ['plan_required', 'This needs a paid plan', ''],
  ['agent_paused', 'Your live agent is paused', 'Buy one-time credits'],
];
for (const [code, title, buy] of dialogWords) {
  test(`DIALOG a 402 ${code} opens the global dialog with See plans${buy ? ' and Buy one-time credits' : ' only'}`, async ({ page }) => {
    await host(page, { homeRun: { status: 402, code }, status: statusOf({ available: 0 }) });
    await page.goto('/');
    await page.getByRole('textbox', { name: 'Talk to your designer' }).fill('How is my bakery agent doing?');
    await page.getByRole('button', { name: 'Ask the brain' }).click();
    const dialog = page.getByRole('dialog', { name: title });
    await expect(dialog).toBeVisible();
    await expect(dialog.getByRole('button', { name: 'See plans' })).toBeVisible();
    await expect(dialog.getByRole('button', { name: buy || 'Buy one-time credits' })).toHaveCount(buy ? 1 : 0);
    await page.screenshot({ path: `${EVIDENCE}/dialog-${code}-dark.png` });
    await dialog.getByRole('button', { name: 'See plans' }).click();
    await expect(page).toHaveURL(/\/pricing$/);
    await expect(page.getByRole('dialog')).toHaveCount(0);
  });
}

// The three 402 bodies the platform can answer with all open the same dialog (api/paymentNeeded.ts): the platform's own `detail` object, billingkit's
// flat `{"error": code, "message"}` and the agent gateway's `{"error": {"code", "message"}}`.
const shapes: [RefusalShape, string, string][] = [
  ['detail', 'insufficient_credits', 'You are out of credits'],
  ['library', 'insufficient_credits', 'You are out of credits'],
  ['gateway', 'agent_paused', 'Your live agent is paused'],
];
for (const [shape, code, title] of shapes) {
  test(`DIALOG the ${shape} 402 body (${code}) opens the global dialog`, async ({ page }) => {
    await host(page, { homeRun: { status: 402, code, shape }, status: statusOf({ available: 0 }) });
    await page.goto('/');
    await page.getByRole('textbox', { name: 'Talk to your designer' }).fill('How is my bakery agent doing?');
    await page.getByRole('button', { name: 'Ask the brain' }).click();
    await expect(page.getByRole('dialog', { name: title })).toBeVisible();
  });
}

test('DIALOG Buy one-time credits goes to the pack picker, and Not now closes it', async ({ page }) => {
  await host(page, { homeRun: { status: 402, code: 'insufficient_credits' }, status: proStatus() });
  await page.goto('/');
  await page.getByRole('textbox', { name: 'Talk to your designer' }).fill('Hello');
  await page.getByRole('button', { name: 'Ask the brain' }).click();
  await page.getByRole('dialog', { name: 'You are out of credits' }).getByRole('button', { name: 'Not now' }).click();
  await expect(page.getByRole('dialog')).toHaveCount(0);
  await page.getByRole('button', { name: 'Ask the brain' }).click();
  await page.getByRole('dialog', { name: 'You are out of credits' }).getByRole('button', { name: 'Buy one-time credits' }).click();
  await expect(page).toHaveURL(/\/settings\/billing\?buy=1/);
  await expect(page.getByRole('region', { name: 'Buy one-time credits' })).toBeVisible();
});

test('CHIP the credits left show near the brief box and say so when they run out', async ({ page }) => {
  await host(page, { status: proStatus() });
  await page.goto('/');
  await expect(page.getByRole('link', { name: '46,000 credits left' })).toBeVisible();
  const out = await host(page, { status: statusOf({ available: 0 }) });
  await page.goto('/');
  await expect(page.getByRole('link', { name: 'Out of credits' })).toBeVisible();
  expect(out.calls.length).toBeGreaterThan(0);
});

test('REFERRAL ?ref=CODE counts the click, keeps a 30-day cookie, leaves the address clean, and is attached once signed in', async ({ page }) => {
  const state = await host(page);
  await page.goto('/pricing?ref=jane');
  await expect.poll(() => calls(state, 'POST', '/referrals/click').length).toBe(1);
  expect(calls(state, 'POST', '/referrals/click')[0].body).toEqual({ code: 'jane' });
  await expect(page).toHaveURL(/\/pricing$/);                        // ref is removed so a reload does not count again
  const cookie = (await page.context().cookies()).find(item => item.name === 'ref');
  expect(cookie?.value).toBe('jane');
  expect(cookie?.sameSite).toBe('Lax');
  expect((cookie?.expires ?? 0) - Date.now() / 1000).toBeGreaterThan(29 * 86400);
  await expect.poll(() => calls(state, 'POST', '/referrals').length).toBe(1);
  expect(calls(state, 'POST', '/referrals')[0].body).toEqual({ code: 'jane' });
  // an invalid code leaves no cookie; a second link never replaces the first
  await page.context().clearCookies();
  await page.goto('/?ref=nobody');
  await expect.poll(() => calls(state, 'POST', '/referrals/click').length).toBe(2);
  expect((await page.context().cookies()).find(item => item.name === 'ref')).toBeUndefined();
});

test('REFERRAL billing off: a ?ref= link does nothing and calls nothing', async ({ page }) => {
  const state = await host(page, { billing: false });
  await page.goto('/?ref=jane');
  await expect(page.getByRole('textbox', { name: 'Talk to your designer' })).toBeVisible();
  expect(calls(state, 'POST', '/referrals/click')).toHaveLength(0);
  expect((await page.context().cookies()).find(item => item.name === 'ref')).toBeUndefined();
});

test('AFFILIATE a non-affiliate applies, then sees the dashboard and saves payout details that come back masked', async ({ page }) => {
  const state = await host(page);
  await page.goto('/affiliate');
  await expect(page.getByRole('heading', { name: 'Become an affiliate' })).toBeVisible();
  await page.getByLabel('Name to show').fill('Jane Creator');
  await page.getByLabel('Link code (optional)').fill('jane');
  await page.getByRole('button', { name: 'Apply' }).click();
  expect(calls(state, 'POST', '/affiliate/apply')[0].body).toEqual({ name: 'Jane Creator', code: 'jane' });
  await expect(page.getByText('Waiting for approval').first()).toBeVisible();
  // the dashboard: link, stats, rates, sales, payouts
  await expect(page.getByText('https://app.agentogami.com/?ref=jane')).toBeVisible();
  await expect(page.getByRole('table', { name: 'Your rates' })).toContainText('Pro · Billed monthly');
  await expect(page.getByRole('table', { name: 'Your rates' })).toContainText('40%');
  await expect(page.getByText('$45.00', { exact: true })).toBeVisible();      // available, from available_display
  await expect(page.getByRole('table', { name: 'Latest sales' })).toContainText('$14.70');
  await expect(page.getByRole('table', { name: 'Payouts' })).toContainText('PP-7XK');
  // payout settings
  await page.getByLabel('PayPal email').fill('jane.pay@example.com');
  await page.getByRole('button', { name: 'Save payout details' }).click();
  await expect(page.getByRole('status').filter({ hasText: 'Payout details saved.' })).toBeVisible();
  expect(calls(state, 'PUT', '/affiliate/payout')[0].body).toEqual({ method: 'paypal', details: { email: 'jane.pay@example.com' } });
  const saved = page.locator('.billing-saved');
  await expect(saved).toContainText('j***@example.com');
  await expect(saved).not.toContainText('jane.pay');
  await page.screenshot({ path: `${EVIDENCE}/affiliate-dark-1440.png`, fullPage: true });
});

test('ADMIN every Billing tab renders, in the console and by address', async ({ page }) => {
  const state = await host(page, { operator: true });
  await page.goto('/admin/people');
  await page.getByRole('navigation', { name: 'Operator sections' }).getByRole('link', { name: 'Billing', exact: true }).click();
  await expect(page).toHaveURL(/\/admin\/billing\/overview$/);
  const tabs = page.getByRole('tablist', { name: 'Billing sections' });
  await expect(tabs.getByRole('tab')).toHaveText(['Overview', 'Settings', 'Campaigns', 'Affiliates', 'Commissions', 'Payouts']);
  await expect(page.getByRole('heading', { name: 'Affiliate program' })).toBeVisible();
  await expect(page.getByText('Black Friday')).toBeVisible();
  for (const [tab, check] of [
    ['Settings', () => expect(page.getByLabel('Affiliate program is on')).toBeChecked()],
    ['Campaigns', () => expect(page.getByRole('table', { name: 'Campaigns' })).toContainText('Black Friday')],
    ['Affiliates', () => expect(page.getByRole('table', { name: 'Affiliates' })).toContainText('Jane Creator')],
    ['Commissions', () => expect(page.getByRole('table', { name: 'Commissions' })).toContainText('$14.70')],
    ['Payouts', () => expect(page.getByRole('table', { name: 'Due' })).toContainText('Jane Creator')],
  ] as const) {
    await tabs.getByRole('tab', { name: tab }).click();
    await expect(page).toHaveURL(new RegExp(`/admin/billing/${tab.toLowerCase()}$`));
    await check();
  }
  // an unknown tab goes to the overview; the tab survives a reload
  await page.goto('/admin/billing/nonsense');
  await expect(page).toHaveURL(/\/admin\/billing\/overview$/);
  await page.goto('/admin/billing/campaigns');
  await expect(page.getByRole('table', { name: 'Campaigns' })).toBeVisible();
  expect(state.calls.some(call => call.path.startsWith('/admin/'))).toBe(true);
  await page.screenshot({ path: `${EVIDENCE}/admin-campaigns-dark-1440.png`, fullPage: true });
});

test('ADMIN settings send only what changed; Restore defaults asks in the page first', async ({ page }) => {
  const state = await host(page, { operator: true });
  await page.goto('/admin/billing/settings');
  await page.getByLabel('Monthly plan (%)').first().fill('30');
  await page.getByRole('button', { name: 'Save settings' }).click();
  await expect(page.getByRole('status').filter({ hasText: 'Settings saved.' })).toBeVisible();
  expect(calls(state, 'PATCH', '/admin/program')[0].body).toEqual({ discount: { month: 30, year: 35 } });
  await page.getByRole('button', { name: 'Restore defaults' }).click();
  expect(calls(state, 'POST', '/admin/program/reset')).toHaveLength(0);
  await page.getByRole('group', { name: 'Restore the defaults?' }).getByRole('button', { name: 'Restore defaults' }).click();
  await expect(page.getByRole('status').filter({ hasText: 'Defaults restored.' })).toBeVisible();
  expect(calls(state, 'POST', '/admin/program/reset')).toHaveLength(1);
});

test('ADMIN Create payout and Mark paid are confirmed in the page, show the details only here, and send the reference', async ({ page }) => {
  const state = await host(page, { operator: true });
  await page.goto('/admin/billing/payouts');
  const due = page.getByRole('table', { name: 'Due' });
  await expect(due).toContainText('$45.00');
  await expect(due).toContainText('jane.pay@example.com');            // the one admin screen that shows payout details
  await due.getByRole('button', { name: 'Create payout for Jane Creator' }).click();
  const create = page.getByRole('group', { name: 'Create this payout?' });
  await expect(create).toContainText('Jane Creator');
  await expect(create).toContainText('$45.00');
  await expect(create).toContainText('PayPal');
  expect(calls(state, 'POST', '/admin/payouts')).toHaveLength(0);     // nothing is sent before the person confirms
  await create.getByRole('button', { name: 'Back' }).click();
  expect(calls(state, 'POST', '/admin/payouts')).toHaveLength(0);
  await due.getByRole('button', { name: 'Create payout for Jane Creator' }).click();
  await page.getByRole('group', { name: 'Create this payout?' }).getByRole('button', { name: 'Create payout' }).click();
  await expect(page.getByRole('status').filter({ hasText: 'Payout of $45.00 created for Jane Creator' })).toBeVisible();
  expect(calls(state, 'POST', '/admin/payouts')[0].body).toEqual({ affiliate_id: 'aff1' });
  // History: mark paid with the transfer reference
  await page.getByRole('group', { name: 'Payouts view' }).getByRole('button', { name: 'History' }).click();
  await page.getByRole('button', { name: 'Mark the payout to Jane Creator paid' }).click();
  const paid = page.getByRole('group', { name: 'Mark this payout paid?' });
  await expect(paid).toContainText('Do this only after the money was sent');
  await paid.getByLabel('Transfer reference').fill('PP-9ZZ');
  expect(calls(state, 'POST', '/admin/payouts/p1/paid')).toHaveLength(0);
  await paid.getByRole('button', { name: 'Mark paid' }).click();
  await expect(page.getByRole('status').filter({ hasText: 'Payout to Jane Creator marked paid.' })).toBeVisible();
  expect(calls(state, 'POST', '/admin/payouts/p1/paid')[0].body).toEqual({ reference: 'PP-9ZZ' });
  await expect(page.getByRole('table', { name: 'History' })).toContainText('PP-9ZZ');
  await page.screenshot({ path: `${EVIDENCE}/admin-payouts-dark-1440.png`, fullPage: true });
});

test('ADMIN payout details never appear on the Affiliates tab, and non-operators get no Billing section', async ({ page }) => {
  await host(page, { operator: true });
  await page.goto('/admin/billing/affiliates');
  await page.getByRole('button', { name: 'Open Jane Creator' }).click();
  await expect(page.getByRole('region', { name: 'Affiliate Jane Creator' })).toBeVisible();
  expect(await page.locator('body').innerText()).not.toContain('secret.pay');   // the host sent them; this tab does not draw them
  await host(page, { operator: false });
  await page.goto('/admin/billing/overview');
  await expect(page.getByRole('alert').filter({ hasText: /Operator access/i })).toBeVisible();
});

test('OFF billing is hidden everywhere when GET /api/billing/plans is 404, and the agents pages still work', async ({ page }) => {
  await host(page, { billing: false, operator: true });
  await page.goto('/');
  await expect(page.getByRole('textbox', { name: 'Talk to your designer' })).toBeVisible();
  await expect(page.getByRole('link', { name: /credits left|Out of credits/ })).toHaveCount(0);
  await page.getByRole('button', { name: 'User menu' }).click();
  await expect(page.getByRole('link', { name: 'Operator area' })).toBeVisible();
  await expect(page.getByRole('link', { name: 'Pricing' })).toHaveCount(0);
  await expect(page.getByRole('link', { name: 'Plan and billing' })).toHaveCount(0);
  await expect(page.getByRole('link', { name: 'Affiliate program' })).toHaveCount(0);
  for (const address of ['/pricing', '/settings/billing', '/affiliate', '/billing/success?session_id=x']) {
    await page.goto(address);
    await expect(page.getByRole('heading', { name: 'Billing is not turned on here' })).toBeVisible();
  }
  await page.goto('/admin/overview');
  await expect(page.getByRole('navigation', { name: 'Operator sections' }).getByRole('link', { name: 'Billing' })).toHaveCount(0);
  await page.goto('/admin/billing/overview');
  await expect(page.getByRole('heading', { name: 'Section not found' })).toBeVisible();
  await page.goto('/new');   // slice 7: the old build address lands on Home
  await expect(page.getByRole('textbox', { name: 'Talk to your designer' })).toBeVisible();
});

test('MENU with billing on, the account menu links to Plan and billing, Pricing and the Affiliate program', async ({ page }) => {
  await host(page);
  await page.goto('/');
  await page.getByRole('button', { name: 'User menu' }).click();
  await page.getByRole('link', { name: 'Plan and billing' }).click();
  await expect(page).toHaveURL(/\/settings\/billing$/);
  await page.getByRole('button', { name: 'User menu' }).click();
  await expect(page.getByRole('link', { name: 'Pricing' })).toBeVisible();
  await expect(page.getByRole('link', { name: 'Affiliate program' })).toBeVisible();
});

// ---- clear pricing. Every figure below is worked out from the fixture catalog (billing-fixtures.ts), not typed into the page. -------
// per 1,000 credits = price / (allowance x months) x 1000, a plan's rounded UP to the cent and a pack's DOWN (Max 149/150 = 0.9933 -> $1.00);
// the cheapest pack is 160,000 for $200 = $1.25 per 1,000; saving = 1 - plan / pack, rounded DOWN.
const packRegion = (page: Page, name: string) => page.getByRole('region', { name, exact: true });
/** Serve a changed copy of the catalog on /pricing (a later route wins over the fixture's own). */
async function changedCatalog(page: Page, change: (copy: typeof catalog) => void) {
  await page.route('**/api/billing/plans', route => {
    const copy = JSON.parse(JSON.stringify(catalog)) as typeof catalog;
    change(copy);
    return route.fulfill({ json: copy });
  });
}

test('PRICING each paid plan shows its price per 1,000 credits and how much cheaper it is than the cheapest one-time pack, rounded down', async ({ page }) => {
  await host(page, { campaign: false });
  await page.goto('/pricing');
  const cheaper = (pct: number) => `${pct}% cheaper than one-time credits`;
  for (const [name, per, pct] of [['Pro', '$1.09', 12], ['Max', '$1.00', 20], ['Ultra', '$0.89', 29]] as const) {
    await expect(plan(page, name)).toContainText(`${per} per 1,000 credits`);
    await expect(plan(page, name)).toContainText(cheaper(pct));
  }
  await period(page, 'Yearly · 2 months free').click();
  for (const [name, per, pct] of [['Pro', '$0.91', 27], ['Max', '$0.83', 33], ['Ultra', '$0.74', 40]] as const) {
    await expect(plan(page, name)).toContainText(`${per} per 1,000 credits`);
    await expect(plan(page, name)).toContainText(cheaper(pct));
  }
  // the Free card makes no price claim
  await expect(plan(page, 'Free')).toContainText('Design and test with no card');
  await expect(plan(page, 'Free')).not.toContainText('per 1,000');
  await expect(plan(page, 'Free')).not.toContainText('cheaper');
});

test('PRICING the yearly option names the months saved only when every paid plan agrees', async ({ page }) => {
  await host(page);
  await page.goto('/pricing');
  await expect(period(page, 'Monthly')).toBeVisible();
  await expect(period(page, 'Yearly · 2 months free')).toBeVisible();     // 12 - 490/49, 12 - 1490/149, 12 - 3990/399
  // Max's yearly price changes so the plans no longer agree: the label is plain
  await changedCatalog(page, copy => { copy.plans[2].prices.year = '1250'; });
  await page.goto('/pricing');
  await expect(period(page, 'Yearly')).toBeVisible();
  await expect(page.getByRole('group', { name: 'Billing period' })).not.toContainText('free');
});

test('PRICING one-time credits: a card per pack with credits, price and price per 1,000, the plain rules line, and the plan-or-credits comparison', async ({ page }) => {
  await host(page);
  await page.goto('/pricing');
  const note = page.locator('#billing-packs ~ p');
  await expect(note).toHaveText("No subscription needed. Valid for 12 months. Used after your plan's monthly credits. Going live needs a plan.");
  for (const [name, price, per] of [['20,000 credits', '$30', '$1.50'], ['55,000 credits', '$75', '$1.36'], ['160,000 credits', '$200', '$1.25']] as const) {
    const card = packRegion(page, name);
    await expect(card).toContainText(price);
    await expect(card).toContainText(`${per} per 1,000 credits`);
    await expect(card.getByRole('button', { name: `Buy ${name}` })).toBeEnabled();
  }
  const compare = page.getByRole('heading', { name: 'Plan or one-time credits?' });
  await expect(compare).toBeVisible();
  const section = page.locator('section[aria-labelledby="billing-compare"]');
  await expect(section).toContainText('The lowest price per credit.');
  await expect(section).toContainText('Unused ones do not roll over.');
  await expect(section).toContainText('the plan stays until the end of the period you paid for', { ignoreCase: true });
  await expect(section).toContainText('No subscription needed.');
  await expect(section).toContainText('Valid for 12 months.');
  await expect(section).toContainText('Cost more per credit than a plan.');
  // the rules line follows the catalog: credits that never expire, and a Free plan that can go live
  await changedCatalog(page, copy => { copy.credits.expire_after_days = null as never; copy.plans[0].features.live_agents = 1; });
  await page.goto('/pricing');
  await expect(page.locator('#billing-packs ~ p')).toHaveText("No subscription needed. One-time credits never expire. Used after your plan's monthly credits.");
});

test('PRICING a signed-in Free account presses Buy on the $30 pack: the checkout gets the pack and the browser goes to the returned address (mocked Stripe)', async ({ page }) => {
  const state = await host(page, { status: statusOf() });
  await page.goto('/pricing');
  await packRegion(page, '20,000 credits').getByRole('button', { name: 'Buy 20,000 credits' }).click();
  await expect(page.getByRole('heading', { name: 'Stripe test page' })).toBeVisible();
  expect(page.url()).toContain('/__stripe/checkout/cs_test');
  expect(calls(state, 'POST', '/credits/checkout')).toHaveLength(1);
  expect(calls(state, 'POST', '/credits/checkout')[0].body).toEqual({ pack: 'flex_20k' });
});

test('PRICING a signed-out Buy keeps the pack in this tab, opens sign-in, and starts the checkout once signed in', async ({ page }) => {
  const state = await host(page, { signedIn: false, google: false });
  await page.goto('/pricing');
  await packRegion(page, '55,000 credits').getByRole('button', { name: 'Buy 55,000 credits' }).click();
  await expect(page).not.toHaveURL(/pack=/);                              // nothing in the address can start a checkout
  expect(calls(state, 'POST', '/credits/checkout')).toHaveLength(0);   // nothing starts before sign-in
  const dialog = page.getByRole('dialog', { name: 'Sign in' });
  await expect(dialog).toBeVisible();
  await dialog.getByLabel('Token').fill('akt-fixture-token');
  await dialog.getByRole('button', { name: 'Save token' }).click();
  await expect(page.getByRole('heading', { name: 'Stripe test page' })).toBeVisible();
  expect(calls(state, 'POST', '/credits/checkout')[0].body).toEqual({ pack: 'flex_55k' });
});

// Review ratchet: a plan chosen signed out and then a pack (or the other way round) starts only the LAST choice after sign-in.
for (const [first, last] of [['plan', 'pack'], ['pack', 'plan']] as const) {
  test(`PRICING signed out, a ${first} and then a ${last}: after sign-in only the ${last} checkout starts`, async ({ page }) => {
    const state = await host(page, { signedIn: false, google: false });
    await page.goto('/pricing');
    const dialog = page.getByRole('dialog', { name: 'Sign in' });
    const choose = async (what: 'plan' | 'pack') => {
      if (what === 'plan') await plan(page, 'Pro').getByRole('button', { name: 'Subscribe to Pro' }).click();
      else await packRegion(page, '20,000 credits').getByRole('button', { name: 'Buy 20,000 credits' }).click();
      await expect(dialog).toBeVisible();
    };
    await choose(first);
    await page.keyboard.press('Escape');
    await expect(dialog).toBeHidden();
    await choose(last);
    await dialog.getByLabel('Token').fill('akt-fixture-token');
    await dialog.getByRole('button', { name: 'Save token' }).click();
    await expect(page.getByRole('heading', { name: 'Stripe test page' })).toBeVisible();
    if (last === 'pack') {
      expect(calls(state, 'POST', '/credits/checkout').map(call => call.body)).toEqual([{ pack: 'flex_20k' }]);
      expect(calls(state, 'POST', '/checkout')).toHaveLength(0);
    } else {
      expect(calls(state, 'POST', '/checkout').map(call => call.body)).toEqual([{ plan: 'pro', interval: 'month' }]);
      expect(calls(state, 'POST', '/credits/checkout')).toHaveLength(0);
    }
  });
}

test('PRICING in Persian the price per 1,000 credits is all Persian (no catalog unit word)', async ({ page }) => {
  await page.addInitScript(() => localStorage.setItem('agentogami_studio_language', 'fa'));
  await host(page, { campaign: false });
  await page.goto('/pricing');
  await expect(page.locator('main')).toContainText('برای هر ۱٬۰۰۰ اعتبار');
  await expect(page.locator('main')).not.toContainText('credits');
});

test('PRICING a failed pack checkout shows the error next to the packs and the Buy button works again', async ({ page }) => {
  const state = await host(page, { status: statusOf(), packCheckoutFails: true });
  await page.goto('/pricing');
  const buy = packRegion(page, '160,000 credits').getByRole('button', { name: 'Buy 160,000 credits' });
  await buy.click();
  await expect(page.getByRole('alert').filter({ hasText: 'We could not start the payment page.' })).toBeVisible();
  await expect(buy).toBeEnabled();
  await expect(page.getByRole('button', { name: /^Buy / })).toHaveCount(3);
  expect(calls(state, 'POST', '/credits/checkout')).toHaveLength(1);
  state.packCheckoutFails = false;
  await buy.click();
  await expect(page.getByRole('heading', { name: 'Stripe test page' })).toBeVisible();
  expect(calls(state, 'POST', '/credits/checkout')).toHaveLength(2);
});

test('PRICING with require_subscription the page says one-time credits are for paid plans and offers no Buy button to a Free or signed-out visitor', async ({ page }) => {
  const free = await host(page, { status: statusOf(), requireSubscription: true });
  await page.goto('/pricing');
  await expect(page.locator('#billing-packs ~ p')).toContainText("One-time credits are for paid plans. They are used after your plan's monthly credits.");
  await expect(packRegion(page, '20,000 credits')).toBeVisible();
  await expect(page.getByRole('button', { name: /^Buy / })).toHaveCount(0);
  await expect(page.locator('section[aria-labelledby="billing-compare"]')).toContainText('Needs a paid plan.');
  await expect(page.locator('#billing-packs ~ p')).not.toContainText('No subscription needed');
  expect(calls(free, 'POST', '/credits/checkout')).toHaveLength(0);
  await host(page, { signedIn: false, google: false, requireSubscription: true });
  await page.goto('/pricing');
  await expect(packRegion(page, '20,000 credits')).toBeVisible();
  await expect(page.getByRole('button', { name: /^Buy / })).toHaveCount(0);
  // a subscriber may buy them
  await host(page, { status: proStatus(), requireSubscription: true });
  await page.goto('/pricing');
  await expect(page.getByRole('button', { name: /^Buy / })).toHaveCount(3);
});

// Stripe adds sales tax on top of the prices at checkout, so each screen that shows a price before a purchase says once that the prices
// are in USD plus tax. The out-of-credits dialog shows no price (it only points to the two screens below), so it carries no note.
const TAX = 'Prices in USD, plus applicable tax.';
const TAX_FA = 'قیمت‌ها به دلار آمریکا، به‌علاوه مالیات قابل اعمال.';
test('TAX the pricing screen says once, beside the billing period, that prices are in USD plus applicable tax', async ({ page }) => {
  await host(page, { campaign: false });
  await page.goto('/pricing');
  const note = page.getByTestId('tax-note');
  await expect(note).toHaveCount(1);
  await expect(note).toHaveText(TAX);
  await expect(note).toHaveClass(/billing-meta/);      // meta text: the muted token, no new colour
  await expect(plan(page, 'Pro')).not.toContainText('tax');
});

test('TAX in Persian the note is Persian', async ({ page }) => {
  await page.addInitScript(() => localStorage.setItem('agentogami_studio_language', 'fa'));
  await host(page, { campaign: false });
  await page.goto('/pricing');
  await expect(page.getByTestId('tax-note')).toHaveText(TAX_FA);
});

test('TAX the buy panel and the change-plan panel each say it once, and the settings page alone says nothing', async ({ page }) => {
  await host(page, { status: proStatus() });
  await page.goto('/settings/billing');
  await expect(page.getByRole('heading', { name: 'Plan and billing', level: 1 })).toBeVisible();
  await expect(page.getByTestId('tax-note')).toHaveCount(0);        // no price is shown before a panel opens
  await page.getByRole('button', { name: 'Buy one-time credits' }).click();
  await expect(page.getByRole('region', { name: 'Buy one-time credits' }).getByTestId('tax-note')).toHaveText(TAX);
  await expect(page.getByTestId('tax-note')).toHaveCount(1);
  await page.getByRole('button', { name: 'Change plan' }).click();
  await expect(page.getByRole('region', { name: 'Change plan' }).getByTestId('tax-note')).toHaveText(TAX);
  await expect(page.getByTestId('tax-note')).toHaveCount(1);
});

test('TAX the out-of-credits dialog shows no price, so it carries no tax note', async ({ page }) => {
  await host(page, { homeRun: { status: 402, code: 'insufficient_credits' }, status: statusOf({ available: 0 }) });
  await page.goto('/');
  await page.getByRole('textbox', { name: 'Talk to your designer' }).fill('Hello');
  await page.getByRole('button', { name: 'Ask the brain' }).click();
  const dialog = page.getByRole('dialog', { name: 'You are out of credits' });
  await expect(dialog).toBeVisible();
  await expect(dialog.getByTestId('tax-note')).toHaveCount(0);
});

test('DIALOG offers both ways out, "Buy one-time credits" and "See plans", with the plan saving worked out from the catalog', async ({ page }) => {
  await host(page, { homeRun: { status: 402, code: 'insufficient_credits' }, status: statusOf({ available: 0 }) });
  await page.goto('/');
  await page.getByRole('textbox', { name: 'Talk to your designer' }).fill('Hello');
  await page.getByRole('button', { name: 'Ask the brain' }).click();
  const dialog = page.getByRole('dialog', { name: 'You are out of credits' });
  await expect(dialog.getByRole('button', { name: 'Buy one-time credits' })).toBeVisible();
  await expect(dialog.getByRole('button', { name: 'See plans' })).toBeVisible();
  await expect(dialog.getByTestId('plans-hint')).toHaveText('Plans save up to 40% per credit.');   // Ultra yearly against the $1.25 pack
  await page.screenshot({ path: `${EVIDENCE}/dialog-saving-dark.png` });
});

test('DIALOG without a catalog saving to claim, the hint is plain; a plan_required dialog offers the plans only, with no saving line', async ({ page }) => {
  await host(page, { homeRun: { status: 402, code: 'insufficient_credits' }, status: statusOf({ available: 0 }) });
  await changedCatalog(page, copy => { copy.credits.packs = copy.credits.packs.map(pack => ({ ...pack, price: '1' })); });
  await page.goto('/');
  await page.getByRole('textbox', { name: 'Talk to your designer' }).fill('Hello');
  await page.getByRole('button', { name: 'Ask the brain' }).click();
  await expect(page.getByRole('dialog', { name: 'You are out of credits' }).getByTestId('plans-hint')).toHaveText('Plans cost less per credit.');
  await host(page, { homeRun: { status: 402, code: 'plan_required' }, status: statusOf() });
  await page.goto('/');
  await page.getByRole('textbox', { name: 'Talk to your designer' }).fill('Hello');
  await page.getByRole('button', { name: 'Ask the brain' }).click();
  const plans = page.getByRole('dialog', { name: 'This needs a paid plan' });
  await expect(plans.getByRole('button', { name: 'See plans' })).toBeVisible();
  await expect(plans.getByTestId('plans-hint')).toHaveCount(0);
});

// The server knows which limit a plan refusal hit (one live agent, a team, developer keys); the engine names no plans. So the dialog says the
// server's own sentence when the 402 carries one, in every body shape, and its generic words only when it carries none. Credits keep their own words.
const PLAN_SENTENCE = 'Your plan includes one live agent, and it is live already. Upgrade your plan to put this agent live.';
for (const shape of ['detail', 'library', 'gateway'] as const) {
  test(`DIALOG a plan refusal with its own sentence (${shape} body) shows that sentence, not the generic one`, async ({ page }) => {
    await host(page, { homeRun: { status: 402, code: 'plan_required', shape, message: PLAN_SENTENCE }, status: statusOf() });
    await page.goto('/');
    await page.getByRole('textbox', { name: 'Talk to your designer' }).fill('Hello');
    await page.getByRole('button', { name: 'Ask the brain' }).click();
    const dialog = page.getByRole('dialog', { name: 'This needs a paid plan' });
    await expect(dialog.getByTestId('payment-body')).toHaveText(PLAN_SENTENCE);
    await expect(dialog).not.toContainText('are part of the paid plans');
  });
}
test('DIALOG a plan refusal without a sentence, and a credits refusal with a short one, keep the dialog\'s own words', async ({ page }) => {
  await host(page, { homeRun: { status: 402, code: 'plan_required', message: '' }, status: statusOf() });
  await page.goto('/');
  await page.getByRole('textbox', { name: 'Talk to your designer' }).fill('Hello');
  await page.getByRole('button', { name: 'Ask the brain' }).click();
  await expect(page.getByRole('dialog', { name: 'This needs a paid plan' }).getByTestId('payment-body')).toContainText('are part of the paid plans');
  await host(page, { homeRun: { status: 402, code: 'insufficient_credits' }, status: statusOf({ available: 0 }) });
  await page.goto('/');
  await page.getByRole('textbox', { name: 'Talk to your designer' }).fill('Hello');
  await page.getByRole('button', { name: 'Ask the brain' }).click();
  await expect(page.getByRole('dialog', { name: 'You are out of credits' }).getByTestId('payment-body')).toContainText('Nothing you built is lost');
});

// ---- both themes, desktop and phone width ----------------------------------------------------------------------------------------------
const screens: [string, string, (page: Page) => Promise<unknown>][] = [
  ['pricing', '/pricing', page => expect(plan(page, 'Pro')).toBeVisible()],
  ['settings', '/settings/billing', page => expect(page.getByRole('region', { name: 'Monthly credits' })).toBeVisible()],
  ['affiliate', '/affiliate', page => expect(page.getByRole('heading', { name: 'Your link' })).toBeVisible()],
  ['admin-overview', '/admin/billing/overview', page => expect(page.getByRole('heading', { name: 'Commissions' })).toBeVisible()],
  ['admin-settings', '/admin/billing/settings', page => expect(page.getByLabel('Affiliate program is on')).toBeVisible()],
  ['admin-campaigns', '/admin/billing/campaigns', page => expect(page.getByRole('table', { name: 'Campaigns' })).toBeVisible()],
  ['admin-affiliates', '/admin/billing/affiliates', page => expect(page.getByRole('table', { name: 'Affiliates' })).toBeVisible()],
  ['admin-commissions', '/admin/billing/commissions', page => expect(page.getByRole('table', { name: 'Commissions' })).toBeVisible()],
  ['admin-payouts', '/admin/billing/payouts', page => expect(page.getByRole('table', { name: 'Due' })).toBeVisible()],
];
for (const theme of ['dark', 'light'] as const) {
  for (const [width, height] of [[1440, 900], [390, 844]] as const) {
    test(`THEME ${theme} at ${width}px: every billing screen draws, with the theme's own surface and no sideways scroll`, async ({ page }) => {
      await page.setViewportSize({ width, height });
      await useTheme(page, theme);
      await host(page, { operator: true, status: proStatus(), affiliate: { id: 'aff1', code: 'jane', name: 'Jane Creator', email: 'jane@example.com', account_id: 'user:1', status: 'active',
        payout_method: null, payout_details: {}, clicks: 14, created_at: '2026-10-20T10:00:00+00:00' } });
      for (const [name, address, ready] of screens) {
        await page.goto(address);
        await ready(page);
        await expect(page.locator('html')).toHaveAttribute('data-theme', theme);
        const light = await page.evaluate(() => {   // is the page colour light? (a canvas resolves any CSS colour to pixels)
          const context = document.createElement('canvas').getContext('2d')!;
          context.fillStyle = getComputedStyle(document.body).backgroundColor;
          context.fillRect(0, 0, 1, 1);
          const [r, g, b] = context.getImageData(0, 0, 1, 1).data;
          return (0.2126 * r + 0.7152 * g + 0.0722 * b) / 255 > 0.5;
        });
        expect(light, `${name} page colour in ${theme}`).toBe(theme === 'light');
        const overflow = await page.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth);
        expect(overflow, `${name} scrolls sideways at ${width}px`).toBeLessThanOrEqual(0);
        await page.screenshot({ path: `${EVIDENCE}/${name}-${theme}-${width}.png`, fullPage: true });
      }
    });
  }
}
test('PEOPLE the operator list gains a Subscription column only when the host sends the plan, and shows Comped for a hand-marked account', async ({ page }) => {
  await host(page, { operator: true });
  const person = (email: string, extra: Record<string, unknown>) => ({ id: `id-${email}`, shadowed: false, email, name: null, account: `acct-${email}`, plan: 'trial', admin: false, source: 'panel',
    invited_by: null, invited_at: null, today_spent_usd: 0, day_cap_usd: 2, ...extra });
  let people = [person('a@example.com', {}), person('b@example.com', {})];
  await page.route('**/api/admin/people', route => route.fulfill({ json: { invites_enabled: true, people } }));
  await page.route('**/api/admin/models', route => route.fulfill({ json: { source: 'x', models: [] } }));
  await page.goto('/admin/people');
  await expect(page.getByRole('table', { name: 'People who can sign in' })).toBeVisible();
  await expect(page.getByRole('columnheader', { name: 'Subscription' })).toHaveCount(0);   // the field is not there yet: today's page, unchanged
  people = [person('a@example.com', { billing_plan: 'pro', billing_comped: false }), person('b@example.com', { billing_plan: 'free', billing_comped: true })];
  await page.reload();
  await expect(page.getByRole('columnheader', { name: 'Subscription' })).toBeVisible();
  await expect(page.getByRole('row').filter({ hasText: 'a@example.com' })).toContainText('Pro');
  await expect(page.getByRole('row').filter({ hasText: 'b@example.com' })).toContainText('Comped');
});

test('OFFERS a referral shows its banner on the pricing page', async ({ page }) => {
  await host(page, { referral: { code: 'jane', affiliate: 'Jane Creator' }, campaign: false });
  await page.goto('/pricing');
  await expect(page.getByText('Jane Creator invited you.')).toBeVisible();
  expect(offersWith(false, { code: 'jane', affiliate: 'Jane Creator' }).referral?.code).toBe('jane');
  expect(catalog.plans).toHaveLength(4);
});
