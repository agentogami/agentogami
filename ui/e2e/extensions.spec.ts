import { expect, test, type Page } from '@playwright/test';
import { host } from './studio-host';

// The Studio extension seam (src/extensions/types.ts). @plain runs against plain Studio, whose registry is empty; @registered
// against the sample registry of e2e/fixtures/extensions. Backend MOCKED by e2e/studio-host.ts.
const menuLinks = async (page: Page) => {
  await page.getByRole('button', { name: 'User menu' }).click();
  return page.locator('#user-settings .shell-user-links a').allTextContents();
};

test('@plain an empty registry changes nothing: no tab row on Usage, only Studio\'s own menu links, no extra page', async ({ page }) => {
  await host(page);
  await page.goto('/usage');
  await expect(page.getByRole('heading', { name: 'Usage, Analytics & Billing', level: 1 })).toBeVisible();
  await expect(page.getByRole('tablist')).toHaveCount(0);
  await expect(page.getByRole('group', { name: 'Usage, Analytics & Billing' })).toBeVisible();
  expect((await menuLinks(page)).map(text => text.replace(/[\d,]+$/, '').trim()))
    .toEqual(['Usage, Analytics & Billing', 'Documentation']);
  await page.goto('/sample-page');
  await expect(page.getByRole('heading', { name: 'The sample page' })).toHaveCount(0);
});

test('@registered a registered tab, menu link and page show; one whose useShown says no does not', async ({ page }) => {
  await host(page);
  await page.goto('/usage');
  await expect(page.getByRole('heading', { name: 'Usage, Analytics & Billing', level: 1 })).toBeVisible();
  const tabs = page.getByRole('tablist', { name: 'Usage sections' });
  await expect(tabs.getByRole('tab')).toHaveText(['Overview', 'Sample tab']);
  await expect(page.getByRole('group', { name: 'Usage, Analytics & Billing' })).toBeVisible();
  await tabs.getByRole('tab', { name: 'Sample tab' }).click();
  await expect(page.getByText('The sample panel')).toBeVisible();
  await expect(page.getByRole('group', { name: 'Usage, Analytics & Billing' })).toHaveCount(0);   // the period belongs to Overview
  const links = await menuLinks(page);
  expect(links).toContain('Sample page');
  expect(links).not.toContain('Never shown');
  await page.getByRole('link', { name: 'Sample page' }).click();
  await expect(page.getByRole('heading', { name: 'The sample page', level: 1 })).toBeVisible();
});

test('@registered an extension\'s words follow the language and cannot replace Studio\'s own', async ({ page }) => {
  await page.addInitScript(() => {   // Persian on the first load only, so the reload below can switch back
    if (!sessionStorage.getItem('language-set')) { sessionStorage.setItem('language-set', '1'); localStorage.setItem('agentogami_studio_language', 'fa'); }
  });
  await host(page);
  await page.goto('/usage');
  await expect(page.getByRole('tab', { name: 'زبانهٔ نمونه' })).toBeVisible();
  await page.evaluate(() => localStorage.setItem('agentogami_studio_language', 'en'));
  await page.reload();
  await expect(page.getByRole('heading', { name: 'Usage, Analytics & Billing', level: 1 })).toBeVisible();
});

test('@registered an extension\'s words for another language are fetched only when that language is chosen', async ({ page }) => {
  await host(page);
  await page.goto('/usage');
  await expect(page.getByRole('tab', { name: 'Sample tab' })).toBeVisible();
  expect(await page.evaluate(() => (globalThis as { sampleFaLoaded?: boolean }).sampleFaLoaded)).toBeUndefined();   // English: not fetched
  await page.getByRole('button', { name: 'User menu' }).click();
  await page.locator('#user-settings').getByLabel('Language').selectOption('fa');
  await expect(page.getByRole('tab', { name: 'زبانهٔ نمونه' })).toBeVisible();
  expect(await page.evaluate(() => (globalThis as { sampleFaLoaded?: boolean }).sampleFaLoaded)).toBe(true);
});

test('@plain Studio has no billing screens of its own: no pricing page, no credits chip, no admin Billing section, no payment dialog', async ({ page }) => {
  await host(page, { operator: true });
  await page.goto('/pricing');
  await expect(page.getByRole('heading', { name: 'Pricing', level: 1 })).toHaveCount(0);
  await page.goto('/');
  await expect(page.locator('.credits-chip')).toHaveCount(0);
  await page.evaluate(() => window.dispatchEvent(new CustomEvent('agentogami:payment-needed', { detail: { code: 'insufficient_credits' } })));
  await expect(page.getByRole('dialog')).toHaveCount(0);
  await page.goto('/admin/overview');
  await expect(page.getByRole('navigation', { name: 'Operator sections' }).getByRole('link', { name: 'Billing', exact: true })).toHaveCount(0);
  await page.goto('/admin/billing/overview');
  await expect(page.getByRole('heading', { name: 'Section not found' })).toBeVisible();
});

test('@plain the side rail\'s balance is called Credits, not after the plan, since bought and given credits count in it too', async ({ page }) => {
  await host(page);   // the plan is the catalog's free plan, the balance holds credits the plan did not give
  await page.goto('/usage');
  const meter = page.locator('.shell-rail-meter');
  await expect(meter.locator('.shell-rail-meter-label')).toHaveText('Credits');
  await expect(meter).toContainText('8,800');
  await expect(meter).not.toContainText('Free');
});

test('@plain with billing off Studio asks only the catalog under /api/billing, on the first page only, and links to no billing page', async ({ page }) => {
  const state = await host(page, { billing: false, operator: true });
  let firstPage = -1;
  for (const path of ['/', '/usage', '/agents', '/admin/overview']) {
    await page.goto(path);
    await expect(page.locator('#main-content')).toBeVisible();
    const hrefs = await page.locator('a[href]').evaluateAll(links => links.map(link => link.getAttribute('href') ?? ''));
    expect(hrefs.filter(href => /^\/(pricing|settings\/billing|billing\/|affiliate)/.test(href)), path).toEqual([]);
    // the first page's answer is remembered before the next page loads (a page left mid-read cancels it, and the next one asks again)
    await page.waitForFunction(() => Boolean(localStorage.getItem('agentogami:billing-off')));
    if (firstPage < 0) firstPage = state.calls.length;
  }
  await page.getByRole('button', { name: 'User menu' }).click();
  const menu = await page.locator('#user-settings a[href]').evaluateAll(links => links.map(link => link.getAttribute('href') ?? ''));
  expect(menu.filter(href => /^\/(pricing|settings\/billing|affiliate)/.test(href))).toEqual([]);
  // Only the catalog is asked, and its 404 is remembered (api/billingClient.ts): no page after the first asks again. (The dev server's
  // StrictMode may read it twice on the first page: it mounts, cancels and mounts again.)
  expect(firstPage).toBeGreaterThan(0);
  expect(state.calls.length, 'no later page asks again').toBe(firstPage);
  expect(new Set(state.calls.map(call => `${call.method} ${call.path}`))).toEqual(new Set(['GET /plans']));
});

test('@registered a build\'s own page, breadcrumb name, shell part, Home chip and admin section show', async ({ page }) => {
  await host(page, { operator: true });
  await page.goto('/pricing');
  await expect(page.getByRole('heading', { name: 'The sample pricing page', level: 1 })).toBeVisible();   // the build's own page at the path
  await expect(page.getByRole('navigation', { name: 'Breadcrumb' })).toContainText('Sample prices');   // its own breadcrumb name
  await page.goto('/');
  await expect(page.locator('.sample-home-chip')).toHaveText('Sample chip');
  await expect(page.locator('.credits-chip')).toHaveCount(0);
  await page.evaluate(() => window.dispatchEvent(new Event('sample:shell')));
  await expect(page.getByRole('status').filter({ hasText: 'The sample shell part heard its event' })).toBeVisible();
  // Studio has no payment dialog of its own: a payment-needed answer opens nothing of Studio's
  await page.evaluate(() => window.dispatchEvent(new CustomEvent('agentogami:payment-needed', { detail: { code: 'insufficient_credits' } })));
  await expect(page.getByRole('dialog')).toHaveCount(0);
  await page.goto('/admin/overview');
  const nav = page.getByRole('navigation', { name: 'Operator sections' });
  await expect(nav.getByRole('link', { name: 'Sample section' })).toBeVisible();
  await expect(nav.getByRole('link', { name: 'Billing', exact: true })).toHaveCount(0);
  await expect(nav.getByRole('link', { name: 'Never shown' })).toHaveCount(0);
  await nav.getByRole('link', { name: 'Sample section' }).click();
  await expect(page.getByRole('heading', { name: 'Sample section', level: 1 })).toBeVisible();
  await expect(page.getByText('A section a build adds')).toBeVisible();
  await page.goto('/admin/sample/two');
  await expect(page.locator('.sample-admin-panel')).toHaveText('The sample admin panel two');
  await page.goto('/admin/billing/overview');
  await expect(page.getByRole('heading', { name: 'Section not found' })).toBeVisible();
});

/** The session answer of a team person of pat@example.com's account (Google sign-in). */
const teamSession = (role: 'builder' | 'member') => ({ google: true, signed_in: true, email: 'mia@example.com', name: 'Mia', team: true,
  role, team_owner_email: 'pat@example.com', operator: false });

test('@plain a team member is never asked for the account\'s balance, which the host refuses them', async ({ page }) => {
  const state = await host(page);
  await page.route('**/api/auth/session', route => route.fulfill({ json: teamSession('member') }));
  await page.route('**/api/team/agents', route => route.fulfill({ json: { agents: [] } }));
  for (const path of ['/', '/workspaces/ws_000000000000/chat']) {
    await page.goto(path);
    await expect(page.locator('#main-content').first()).toBeVisible();
    await page.getByRole('button', { name: 'User menu' }).click();
    await page.waitForTimeout(500);
  }
  expect(state.calls.map(call => `${call.method} ${call.path}`).filter(call => call !== 'GET /plans')).toEqual([]);
});

test('@registered a team builder who opens a build\'s billing page reads that the account\'s owner manages it', async ({ page }) => {
  await host(page);
  await page.route('**/api/auth/session', route => route.fulfill({ json: teamSession('builder') }));
  await page.goto('/pricing');
  await expect(page.getByRole('heading', { name: "Billing is managed by the account's owner", level: 2 })).toBeVisible();
  await expect(page.getByText('Ask \u2068pat@example.com\u2069 if the account needs more credits or another plan.', { exact: false })).toBeVisible();
  await expect(page.getByRole('heading', { name: 'The sample pricing page' })).toHaveCount(0);
  await page.getByRole('link', { name: 'Back to home' }).click();
  await expect(page).toHaveURL(/\/$/);
});
