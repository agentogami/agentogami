import { expect, test, type Page } from '@playwright/test';
import { catalog } from './studio-host';
import { overviewFixture } from './admin-overview-fixtures';
import type { AdminOverview } from '../src/api/overviewClient';

// The operator's Overview, mocked at the network with the contract of GET /api/admin/overview (hosts/admin_overview.py): the sections and
// their numbers in English and Persian, the 7 and 30 day windows, a missing figure hidden or a dash, the error with its retry, and the
// layout at wide, 950 px and 390 px in both colour schemes. ADMIN_OVERVIEW_SHOTS=<folder> also saves the pictures.
const unavailable = { state: 'unavailable', data: null, reason: 'not projected' };
const tenants = { tenants: [{ tenant_id: 'tenant-private-id', runs: [], operations: [], approvals: [], pending_approvals: 2,
  expired_pending_approvals: 0, budget_scopes: [], ledger: unavailable, residency: unavailable, admission: unavailable, workspaces: unavailable }] };

type Host = { asked: string[]; answer: (days: 7 | 30) => AdminOverview | 'broken' };

async function host(page: Page): Promise<Host> {
  const state: Host = { asked: [], answer: days => overviewFixture(days) };
  await page.route('**/v1/**', route => route.fulfill({ json: { pending: [], agents: [], workspaces: [], choices: [], tools: [], secrets: [], diffs: [] } }));
  await page.route(/\/api\//, route => {
    const url = new URL(route.request().url());
    const path = url.pathname;
    if (!path.startsWith('/api/')) return route.continue();
    if (path === '/api/auth/session') return route.fulfill({ json: { google: true, signed_in: true, email: 'owner@example.com', name: 'Owner' } });
    if (path === '/api/admin/tenants') return route.fulfill({ json: tenants });
    if (path === '/api/home') return route.fulfill({ json: { agents: [{ workspace_id: 'ws_shop', name: 'Shop helper', status: 'draft', version: null, spend: null }] } });
    if (path === '/api/inbox') return route.fulfill({ json: { approvals: [], questions: [], count: 0 } });
    if (path === '/api/billing/plans') return route.fulfill({ json: catalog });
    if (path === '/api/admin/overview') {
      const days = url.searchParams.get('days') === '30' ? 30 : 7;
      state.asked.push(`days=${url.searchParams.get('days')}`);
      const body = state.answer(days);
      return body === 'broken' ? route.fulfill({ status: 500, json: { detail: 'broken' } }) : route.fulfill({ json: body });
    }
    return route.fulfill({ status: 404, json: { detail: 'Not Found' } });
  });
  return state;
}

const region = (page: Page, name: string) => page.getByRole('region', { name, exact: true });

test('ADMIN-OVERVIEW the sections show the numbers the host gave, and the chart has the same numbers as a table', async ({ page }) => {
  const errors: string[] = [];
  page.on('pageerror', error => errors.push(error.message));
  const state = await host(page);
  await page.goto('/admin/overview');
  await expect(page.getByRole('heading', { name: 'Overview', level: 1 })).toBeVisible();
  await expect(page.getByText('How the platform runs. Numbers refresh every minute.')).toBeVisible();
  const now = region(page, 'Now');
  await expect(now.getByText('Healthy', { exact: true })).toBeVisible();
  await expect(now.getByText('Running', { exact: true })).toBeVisible();
  await expect(now.getByText('a5db631c · 2026-12-09')).toBeVisible();
  await expect(now.locator('div', { has: page.getByText('Live agents', { exact: true }) }).last()).toContainText('4 of 40');
  await expect(now.locator('div', { has: page.getByText('Runs now', { exact: true }) }).last()).toContainText('2');
  await expect(now.locator('div', { has: page.getByText('Failed runs (24 h)', { exact: true }) }).last()).toContainText('3');
  await expect(now.getByText('Keys missing')).toHaveCount(0);                       // the host gave none: the line is not drawn
  await expect(now.getByText('2 approvals waiting for review.')).toBeVisible();
  await expect(page.getByText('$41.20 in 7 days · cache reads 63% of input')).toBeVisible();
  const spend = page.getByRole('table', { name: 'Spend per day and model' });
  await expect(spend.getByRole('row')).toHaveCount(1 + 7);
  await expect(spend.getByRole('row').nth(1)).toContainText('Dec 4');
  const parts = region(page, 'Where it went');
  await expect(parts.getByRole('row').filter({ hasText: 'Brain and tests' })).toContainText('1,204');
  await expect(parts.getByRole('row').filter({ hasText: 'Brain and tests' })).toContainText('9.1M');
  await expect(parts.getByRole('row').filter({ hasText: 'Live agents' })).toContainText('310');
  const models = region(page, 'Models');
  await expect(models.getByRole('row').filter({ hasText: 'gpt-4.1' }).first()).toContainText('1,020');
  await expect(models.getByRole('row').filter({ hasText: 'claude-sonnet-4' })).toContainText('2s / 2.8s');
  await expect(models.getByRole('row').filter({ hasText: 'claude-sonnet-4' })).toContainText('0%');
  const accounts = region(page, 'Accounts');
  await expect(accounts.getByText('12', { exact: true })).toBeVisible();
  await expect(accounts.getByText('(open sign-up 9)')).toBeVisible();
  await expect(accounts.getByRole('row').filter({ hasText: 'u-3f2a91c0b7d4e5f6' })).toContainText('$9.10');
  await expect(accounts.getByRole('link', { name: 'Open People' })).toBeVisible();
  const runs = region(page, 'Runs that did not finish (7 days)');
  await expect(runs).toContainText('time 9 · spend 5');
  await expect(page.getByRole('link', { name: 'Shop helper', exact: true })).toBeVisible();   // Your agents stays below
  await expect(page.getByText('tenant-private-id', { exact: true })).toHaveCount(0);
  expect(new Set(state.asked)).toEqual(new Set(['days=7']));   // asked again once the sign-in is known: never for another window
  expect(errors).toEqual([]);
});

test('ADMIN-OVERVIEW the 30 day button asks for 30 days and shows 30 days of spend', async ({ page }) => {
  const state = await host(page);
  await page.goto('/admin/overview');
  await expect(page.getByRole('button', { name: '7 days', exact: true })).toHaveAttribute('aria-pressed', 'true');
  await page.getByRole('button', { name: '30 days', exact: true }).click();
  await expect(page.getByRole('button', { name: '30 days', exact: true })).toHaveAttribute('aria-pressed', 'true');
  await expect(page.getByRole('table', { name: 'Spend per day and model' }).getByRole('row')).toHaveCount(1 + 30);
  await expect(page.getByText(/in 30 days · cache reads/)).toBeVisible();
  expect(new Set(state.asked)).toEqual(new Set(['days=7', 'days=30']));
  expect(state.asked.at(-1)).toBe('days=30');
});

test('ADMIN-OVERVIEW a figure the host cannot give is left out or a dash, never a zero it did not measure', async ({ page }) => {
  const state = await host(page);
  state.answer = days => {
    const body = overviewFixture(days);
    body.now = { ...body.now, deployer: 'none', live_agents: null, capacity: null };
    body.models = [{ model: 'gpt-4.1', calls: 40, failed: 0, fallback: 0, first_word_ms: { p50: null, p95: null }, total_ms: { p50: null, p95: null } }];
    body.spend = { ...body.spend, cache_read_share: null };
    return body;
  };
  await page.goto('/admin/overview');
  const now = region(page, 'Now');
  await expect(now.getByText('Not set up', { exact: true })).toBeVisible();
  await expect(now.getByText('Live agents')).toHaveCount(0);
  await expect(page.getByText('$41.20 in 7 days', { exact: true })).toBeVisible();
  const row = region(page, 'Models').getByRole('row').filter({ hasText: 'gpt-4.1' });
  await expect(row.locator('td').nth(3)).toHaveText('—');
  await expect(row.locator('td').nth(4)).toHaveText('—');
  await expect(row.locator('td').nth(2)).toHaveText('—');
});

test('ADMIN-OVERVIEW a missing key shows the banner and its count, and the empty window says nothing was spent', async ({ page }) => {
  const state = await host(page);
  state.answer = days => {
    const body = overviewFixture(days);
    body.now = { ...body.now, keys_missing: 2 };
    body.spend = { ...body.spend, total: 0, daily: body.spend.daily.map(item => ({ ...item, cost: 0, by_model: [] })) };
    body.models = []; body.parts = []; body.accounts = { ...body.accounts, top: [] };
    return body;
  };
  await page.goto('/admin/overview');
  await expect(page.getByRole('status').filter({ hasText: 'A model key is missing' })).toBeVisible();
  await expect(region(page, 'Now').locator('div', { has: page.getByText('Keys missing', { exact: true }) }).last()).toContainText('2');
  await expect(page.getByText('Nothing was spent in this window.')).toBeVisible();
  await expect(page.getByRole('table', { name: 'Spend per day and model' })).toHaveCount(0);
  await expect(region(page, 'Models')).toHaveCount(0);
});

test('ADMIN-OVERVIEW when the overview cannot be read it says so, can be retried, and the rest of the page stays', async ({ page }) => {
  const state = await host(page);
  state.answer = () => 'broken';
  await page.goto('/admin/overview');
  await expect(page.getByRole('alert').filter({ hasText: 'The overview is unavailable' })).toBeVisible();
  await expect(page.getByRole('link', { name: 'Shop helper', exact: true })).toBeVisible();
  state.answer = days => overviewFixture(days);
  await page.getByRole('button', { name: 'Try again' }).click();
  await expect(region(page, 'Now')).toBeVisible();
  await expect(page.getByRole('alert')).toHaveCount(0);
});

test('ADMIN-OVERVIEW in Persian the page reads right to left, digits are Persian and model and account ids stay left to right', async ({ page }) => {
  await page.addInitScript(() => localStorage.setItem('agentogami_studio_language', 'fa'));
  await host(page);
  await page.goto('/admin/overview');
  await expect(page.getByRole('heading', { name: 'نمای کلی', level: 1 }).or(page.locator('.operator-content h1'))).toBeVisible();
  await expect(page.locator('html')).toHaveAttribute('dir', 'rtl');
  const now = page.getByRole('region', { name: 'همین حالا' });
  await expect(now).toBeVisible();
  await expect(now).toContainText('۴ از ۴۰');
  await expect(now.locator('.ov-mono').first()).toHaveAttribute('dir', 'ltr');
  const model = page.locator('.ov-models .ov-mono', { hasText: 'gpt-4.1' }).first();
  await expect(model).toHaveAttribute('dir', 'ltr');
  await expect(page.locator('.ov-top .ov-mono').first()).toHaveAttribute('dir', 'ltr');
  await expect(page.getByRole('table', { name: 'هزینهٔ هر روز و هر مدل' })).toHaveCount(1);
  expect(await page.locator('.operator-content').innerText()).not.toMatch(/admin\.ov\./);   // no key shows as itself: every string has a Persian entry
});

// The layout: wide, 950 px (Studio's sidebar open, so the section links sit in a row) and a phone, light and dark, English and Persian.
const shots = process.env.ADMIN_OVERVIEW_SHOTS;
const brokenText = (page: Page) => page.evaluate(() => [...document.querySelectorAll<HTMLElement>(
  '.ov th, .ov .ui-badge, .ov .ov-mono, .ov dt, .ov-legend li, .ov .ui-segmented__item')]
  .filter(element => element.getBoundingClientRect().width > 1 && !(element.closest('thead') && element.closest('thead')!.getBoundingClientRect().width <= 1) && !element.closest('.ov-sr'))
  .map(element => { const range = document.createRange(); range.selectNodeContents(element);
    return { element, lines: range.getBoundingClientRect().height / parseFloat(getComputedStyle(element).lineHeight || '20') }; })
  .filter(item => item.lines > 3.2)
  .map(item => `${item.element.tagName}.${item.element.className} "${item.element.textContent?.trim().slice(0, 30)}" ${item.lines.toFixed(1)} lines`));
const overflowOf = (page: Page) => page.evaluate(() => ({ page: document.documentElement.scrollWidth - document.documentElement.clientWidth,
  content: (() => { const c = document.querySelector<HTMLElement>('.operator-content')!; return c.scrollWidth - c.clientWidth; })(),
  tableCut: Math.max(0, ...[...document.querySelectorAll<HTMLElement>('.operator-content .ui-table-wrap')].map(wrap => wrap.scrollWidth - wrap.clientWidth)) }));

for (const language of ['en', 'fa']) {
  for (const theme of ['light', 'dark'] as const) {
    for (const width of [1440, 950, 390]) {
      test(`ADMIN-OVERVIEW ${language} ${theme} ${width}px: nothing overflows, nothing breaks letter by letter`, async ({ page }) => {
        await page.addInitScript(value => { localStorage.setItem('agentogami_studio_language', value); localStorage.setItem('agentogami_theme', 'system'); }, language);
        await page.emulateMedia({ reducedMotion: 'reduce', colorScheme: theme });
        await page.setViewportSize({ width, height: 1000 });
        await host(page);
        await page.goto('/admin/overview');
        await expect(page.locator('.ov-now')).toBeVisible();
        await expect(page.locator('.ov-models')).toBeVisible();
        expect(await brokenText(page), `${language} ${theme} ${width}`).toEqual([]);
        expect(await overflowOf(page), `${language} ${theme} ${width}`).toEqual({ page: 0, content: 0, tableCut: 0 });
        if (shots) {   // the area scrolls inside the window, so the picture is taken with a window as tall as the page
          await page.setViewportSize({ width, height: 2600 });
          await page.screenshot({ path: `${shots}/overview-${language}-${theme}-${width}.png` });
          await page.setViewportSize({ width, height: 1000 });
        }
        if (width === 390) {   // a table row is a card of labelled lines
          const first = page.locator('.ov-models tbody tr').first();
          expect(await first.evaluate(element => getComputedStyle(element).display)).toBe('block');
          await expect(first.locator('td').first()).toHaveAttribute('data-label', /./);
        }
      });
    }
  }
}
