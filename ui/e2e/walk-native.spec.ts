import { expect, test, type Page } from '@playwright/test';
import { visibleTextProblems } from '../src/components/ui/plain-words.mjs';
import { viewStorageKey } from '../src/store/viewKey';

// T05.22 walk test. Every page the product serves, in both themes, at desktop and
// phone width, against the real kernel host. It fails on a raw workspace or agent ID,
// on a term from 05.23's plain-words list, on sideways scroll at phone width, on a
// page that never leaves its loading state, on a page error, and on a host answer of 500 or more (a page that
// quietly shows nothing because the host failed, as Versions did on a stored spec its response model refused).
const base = process.env.WALK_NATIVE_BASE!;
const token = process.env.WALK_NATIVE_TOKEN!;
const workspace = process.env.WALK_NATIVE_WORKSPACE!;
const rawIds = JSON.parse(process.env.WALK_NATIVE_RAW_IDS ?? '[]') as string[];
// Any identifier-shaped text is a leak, whatever its value: workspace ids and UUIDs.
const idShapes = [/\bws_[0-9a-f]{8,}\b/i, /\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b/i];

const agentTabs = ['design', 'try', 'knowledge', 'tools', 'quality', 'versions'];
const adminSections = ['overview', 'tenants', 'usage', 'budgets', 'models'];
// 05.27: the walk principal has the operator scope, who would start in Advanced. Every page is walked in Simple
// (the view with no raw ids, so the default view stays clean); the Advanced pages are walked in Advanced, where ids
// may be copied but still never shown as text.
const pages: [string, string, 'simple' | 'advanced'][] = [
  ['home', '/', 'simple'], ['inbox', '/inbox', 'simple'], ['new agent', '/new', 'simple'],   // slice 7: /new lands on Home
  ...agentTabs.map(tab => [`agent ${tab}`, `/workspaces/${workspace}/agent/${tab}`, 'simple'] as [string, string, 'simple']),
  ...adminSections.map(section => [`operator ${section}`, `/admin/${section}`, 'simple'] as [string, string, 'simple']),
  ...['design', 'quality', 'files', 'checks', 'activity'].map(tab => [`advanced agent ${tab}`, `/workspaces/${workspace}/agent/${tab}`, 'advanced'] as [string, string, 'advanced']),
];
const viewports = [['desktop', { width: 1280, height: 800 }], ['phone', { width: 390, height: 844 }]] as const;
const themes = ['light', 'dark'] as const;

async function settled(page: Page) {
  await expect(page.locator('main#main-content')).toBeVisible();
  // The Loader primitive is the only loading state (05.23); the page is not walked until it is gone.
  await expect(page.locator('main .ui-loader, main [aria-busy="true"]')).toHaveCount(0, { timeout: 15_000 });
}

for (const [name, path, view] of pages) {
  test(`T05.22 walk: ${name} in both themes at desktop and phone width`, async ({ page }, info) => {
    const errors: string[] = [];
    const failed: string[] = [];
    page.on('pageerror', error => errors.push(error.message));
    await page.addInitScript(value => localStorage.setItem('agentogami_token', value), token);
    await page.addInitScript(([key, value]) => localStorage.setItem(key, value), [viewStorageKey(token), view]);
    // Only /api reaches the host; the retired /v1 serving layer is not part of the walk.
    await page.route('**/v1/**', route => route.fulfill({ status: 410, json: { error: 'retired' } }));
    await page.route(url => url.pathname.startsWith('/api/'), async route => {
      const url = new URL(route.request().url());
      const response = await route.fetch({ url: base + url.pathname + url.search });
      if (response.status() >= 500) failed.push(`${response.status()} ${route.request().method()} ${url.pathname}`);
      await route.fulfill({ response });
    });
    try {
    for (const [width, size] of viewports) {
      await page.setViewportSize(size);
      for (const theme of themes) {
        await page.addInitScript(value => localStorage.setItem('agentogami_theme', value), theme);
        await page.emulateMedia({ colorScheme: theme });
        await page.goto(path);
        await settled(page);
        await expect(page.locator('html')).toHaveAttribute('data-theme', theme);
        const text = await page.locator('body').innerText();
        expect(visibleTextProblems(text, rawIds), `${name} ${width} ${theme}`).toEqual([]);
        for (const shape of idShapes) expect(text, `${name} ${width} ${theme} shows an identifier`).not.toMatch(shape);
        if (width === 'phone') {
          expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth),
            `${name} scrolls sideways at phone width`).toBe(true);
          const phone = page.getByRole('navigation', { name: 'Phone navigation' });
          await expect(phone).toBeVisible();
          expect(await phone.getByRole('link').count() + await phone.getByRole('button').count()).toBeLessThanOrEqual(5);
        }
        await page.screenshot({ path: info.outputPath(`${name.replace(/\W+/g, '-')}-${width}-${theme}.png`), fullPage: true });
      }
    }
    expect(errors).toEqual([]);
    expect(failed, `${name}: the host failed`).toEqual([]);
    } finally {
      // Event streams stay open by design; end their routed requests with the test.
      await page.unrouteAll({ behavior: 'ignoreErrors' });
    }
  });
}
