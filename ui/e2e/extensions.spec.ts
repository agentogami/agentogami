import { expect, test, type Page } from '@playwright/test';
import { host } from './billing-fixtures';

// The Studio extension seam (src/extensions/types.ts). @plain runs against plain Studio, whose registry is empty; @registered
// against the sample registry of e2e/fixtures/extensions. Backend MOCKED by e2e/billing-fixtures.ts.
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
    .toEqual(['Usage, Analytics & Billing', 'Plan and billing', 'Pricing', 'Affiliate program', 'Documentation']);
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
