import { expect, test, type Page } from '@playwright/test';
import { mkdirSync, writeFileSync } from 'node:fs';
import { join } from 'node:path';
import { WS, mockHost } from './e2e-b-lib';

// Design kit v2 (Lagoon) evidence: a screenshot tour of every Studio screen at 1440 and 390, light and dark, and Persian.
// Not part of the fixture run (scripts/run-fixture-specs.mjs): it asserts only that each screen rendered. SHOTS_DIR and
// SHOTS_PREFIX (before, after-p1, ...) say where the pictures go; SHOTS_ONLY narrows the tour to screen names (comma list).
const dir = process.env.SHOTS_DIR ?? join(process.cwd(), '../build/design-shots');
const prefix = process.env.SHOTS_PREFIX ?? 'shot';
const only = (process.env.SHOTS_ONLY ?? '').split(',').filter(Boolean);
const HASH = 'dd37e3d895cefaa3d1fb67d8a1b2c3d4e5f60718293a4b5c6d7e8f90a1b2c3d4';
const OLDER = '0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef';

const agents = [
  { workspace_id: WS, name: 'Blue Door FAQ', status: 'live', version: 3, spend: { settled: { amount: 1240, currency: 'USD' }, held: { amount: 0, currency: 'USD' } } },
  { workspace_id: 'ws_2222222222bb', name: 'Invoice helper', status: 'building', version: null, spend: null },
  { workspace_id: 'ws_3333333333cc', name: 'Returns desk', status: 'needs_you', version: 1, spend: null },
  { workspace_id: 'ws_4444444444dd', name: 'New agent', status: 'draft', version: null, spend: null },
];
const review = () => ({ workspace_id: WS, phases: [{ phase: 'review', label: 'Review', status: 'open', reasons: [] }], current_phase: 'review', sources: [],
  spec: { client_id: 'c1', name: 'Blue Door FAQ', version: HASH, spec_hash: HASH }, gates: { evaluation_id: 'e1', report_sha256: HASH, phase: 'review',
    gates: { complete: true }, failing: [], eligible: true, accepted_exceptions: [], passed: 9, of: 9 },
  approval: { approved: false, rejected: false, event_id: null }, deliver: { clicked: false, event_id: null, available: true, reasons: [] },
  can_approve: true, can_accept_risk: [], blockers: [], evidence: [], draft: null });
const totals = (passed: number, of: number) => ({ passed, failed: of - passed, indeterminate: 0, invalid: 0, incomplete: 0, of });
const quality = () => ({ report: { evaluation_id: 'e1', phase: 'completed',
  current: { version: HASH, totals: totals(8, 9), cost: { settled: 90_900, held: 0, currency: 'USD' }, active_time_s: 13, completed_at: '2026-10-18T12:35:24+00:00' },
  baseline: { version: OLDER, totals: totals(7, 9), cost: { settled: 80_000, held: 0, currency: 'USD' }, active_time_s: 12, completed_at: '2026-10-17T12:00:00+00:00' },
  net_passes: 1, totals: totals(8, 9), by_source: {}, by_tile: {}, failures: [], failures_hidden: 0, regressions: [], fixed: [], untested_tiles: [], incomplete: false,
  incomplete_reason: null, gates: { complete: true, safety: true, easy: true, overall: true, regressions: true, overall_percent: 80, accepted_exceptions: [], eligible: true },
  judge: { model: null, calibrated: false, label: 'uncalibrated' }, accepted_risks: [], requires_version_approval: false },
  coverage: { untested_tiles: [], untested_evidence_settings: null } });
const transcript = { session_id: `brain:${WS}`, latest_run_id: null, messages: [
  { role: 'user', parts: [{ kind: 'text', id: 'u1', text: 'We run a small bakery. Customers ask about opening hours, allergens and orders for cakes.' }] },
  { role: 'assistant', parts: [{ kind: 'text', id: 'a1', text: 'Thanks. I will design an assistant that answers **opening hours**, **allergens** and **cake orders** from your menu and your order sheet.\n\n- It answers from your files only.\n- It asks you before it promises a delivery date.' }] },
  { role: 'user', parts: [{ kind: 'text', id: 'u2', text: 'Yes, and it should never take payments.' }] },
] };

const unavailable = { state: 'unavailable', data: null, reason: 'not projected' };
const tenants = { tenants: [{ tenant_id: 'tenant-1', runs: [{ status: 'completed', count: 12 }, { status: 'failed', count: 1 }],
  operations: [], approvals: [], pending_approvals: 1, expired_pending_approvals: 0, budget_scopes: [],
  ledger: unavailable, residency: unavailable, admission: unavailable, workspaces: unavailable }] };
type Screen = { name: string; path: string; ready: (page: Page) => Promise<void>; options?: Parameters<typeof mockHost>[1]; before?: (page: Page) => Promise<void> };
const seen = (text: string | RegExp) => async (page: Page) => { await expect(page.getByText(text).first()).toBeVisible(); };
const screens: Screen[] = [
  { name: 'home', path: '/', options: { agents }, ready: seen('Invoice helper') },
  { name: 'home-empty', path: '/', options: { agents: [] }, ready: async page => { await expect(page.locator('.shell-main')).not.toBeEmpty(); } },
  { name: 'design', path: `/workspaces/${WS}/agent/design`, options: { agents, review: review(), spec: { version: 1, resolved: { v: 1 } }, transcript }, ready: seen('We run a small bakery') },
  { name: 'quality', path: `/workspaces/${WS}/agent/quality`, options: { agents, review: review(), spec: { version: 1, resolved: { v: 1 } }, quality: quality() }, ready: async page => { await expect(page.locator('.quality-summary')).toBeVisible(); } },
  { name: 'versions', path: `/workspaces/${WS}/agent/versions`, options: { agents, review: review(), spec: { version: 1, resolved: { v: 1 } } }, ready: async page => { await expect(page.locator('.agent-tab-content h2').first()).toBeVisible(); } },
  { name: 'knowledge', path: `/workspaces/${WS}/agent/knowledge`, options: { agents }, ready: async page => { await expect(page.locator('.agent-tab-content h2').first()).toBeVisible(); } },
  { name: 'tools', path: `/workspaces/${WS}/agent/tools`, options: { agents }, ready: async page => { await expect(page.locator('.agent-tab-content h2').first()).toBeVisible(); } },
  { name: 'try', path: `/workspaces/${WS}/agent/try`, options: { agents }, ready: async page => { await expect(page.locator('.native-console').first()).toBeVisible(); } },
  { name: 'conversations', path: `/workspaces/${WS}/agent/conversations`, options: { agents }, ready: async page => { await expect(page.locator('.agent-tab-content h2').first()).toBeVisible(); } },
  { name: 'inbox', path: '/inbox', options: { agents }, ready: async page => { await expect(page.locator('.shell-main h1, .shell-main h2').first()).toBeVisible(); } },
  { name: 'admin', path: '/admin', options: { agents, operator: true }, before: async page => { await page.route('**/api/admin/tenants', route => route.fulfill({ json: tenants })); }, ready: async page => { await expect(page.locator('.shell-main h1, .shell-main h2').first()).toBeVisible(); } },
  { name: 'menu', path: '/', options: { agents }, ready: async page => {
    await expect(page.getByText('Invoice helper')).toBeVisible();
    await page.getByRole('button', { name: 'User menu', exact: true }).click();
    await expect(page.locator('#user-settings')).toBeVisible();
  } },
  { name: 'kit', path: '/e2e/design-system.html', ready: async page => { await expect(page.locator('body')).not.toBeEmpty(); } },
  { name: 'dev-ui', path: '/dev/ui', options: { agents }, ready: async page => { await expect(page.getByRole('heading', { name: 'Design kit' })).toBeVisible(); } },
];
const widths = [1440, 390] as const;
const themes = ['dark', 'light'] as const;

for (const screen of screens.filter(item => only.length === 0 || only.includes(item.name))) {
  for (const language of ['en', 'fa'] as const) {
    if (language === 'fa' && !['home', 'design', 'quality', 'try', 'inbox', 'dev-ui'].includes(screen.name)) continue;
    test(`${screen.name} ${language}`, async ({ page }) => {
      await mockHost(page, screen.options ?? {});
      await screen.before?.(page);
      if (language === 'fa') await page.addInitScript(() => { localStorage.setItem('agentogami_studio_language', 'fa'); });
      mkdirSync(dir, { recursive: true });
      for (const width of widths) {
        for (const theme of themes) {
          await page.addInitScript(value => { localStorage.setItem('agentogami_theme', value); }, theme);
          await page.emulateMedia({ colorScheme: theme, reducedMotion: process.env.SHOTS_CALM ? 'reduce' : 'no-preference' });   // motion on: the aura light shows in the picture
          await page.setViewportSize({ width, height: screen.name === 'dev-ui' ? 3600 : width === 390 ? 844 : 900 });
          await page.goto(screen.path);
          await page.locator('html').evaluate((element, value) => element.setAttribute('data-theme', value), theme);
          await screen.ready(page);
          await page.waitForTimeout(150); // let fonts and the last layout settle for the picture (evidence only, no assertion waits on it)
          await page.screenshot({ path: join(dir, `${prefix}-${screen.name}-${language}-${width}-${theme}.png`), fullPage: width === 390 });
        }
      }
    });
  }
}

// Design kit v2 Phase 6 accessibility audit (SHOTS_AUDIT=1): every visible piece of text on each screen, in both themes, against the
// background it is really drawn on (translucent fills composited up to the first opaque one), WCAG 1.4.3: 4.5:1, or 3:1 for large
// text. Disabled controls are exempt (WCAG). Writes contrast-audit.json beside the pictures and fails on any shortfall.
if (process.env.SHOTS_AUDIT) {
  test('contrast audit', async ({ page }) => {
    const shortfalls: string[] = [];
    for (const screen of screens.filter(item => item.name !== 'kit' && (only.length === 0 || only.includes(item.name)))) {
      for (const theme of themes) {
        await page.unrouteAll({ behavior: 'ignoreErrors' });
        await mockHost(page, screen.options ?? {});
        await screen.before?.(page);
        await page.addInitScript(value => { localStorage.setItem('agentogami_theme', value); }, theme);
        await page.emulateMedia({ colorScheme: theme, reducedMotion: 'reduce' });
        await page.setViewportSize({ width: 1440, height: 1800 });
        await page.goto(screen.path);
        await screen.ready(page);
        // Let finite transitions and animations settle (the reduced-motion rule leaves 0.01 ms transitions in flight).
        await page.evaluate(async () => { await Promise.race([Promise.all(document.getAnimations()
          .filter(animation => animation.effect?.getTiming().iterations !== Infinity).map(animation => animation.finished.catch(() => undefined))),
          new Promise(resolve => setTimeout(resolve, 1500))]); });
        const found = await page.evaluate(() => {
          const canvas = document.createElement('canvas'); canvas.width = canvas.height = 1;
          const context = canvas.getContext('2d', { willReadFrequently: true })!;
          const pixel = (color: string) => { context.clearRect(0, 0, 1, 1); context.fillStyle = '#000'; context.fillStyle = color; context.fillRect(0, 0, 1, 1);
            const [r, g, b, a] = context.getImageData(0, 0, 1, 1).data; return [r, g, b, a / 255]; };
          const lum = ([r, g, b]: number[]) => [r, g, b].map(v => { const c = v / 255; return c <= .04045 ? c / 12.92 : ((c + .055) / 1.055) ** 2.4; })
            .reduce((sum, c, i) => sum + c * [.2126, .7152, .0722][i], 0);
          const background = (node: Element | null): number[] => {
            const layers: number[][] = [];
            for (let current = node; current; current = current.parentElement) {
              const fill = pixel(getComputedStyle(current).backgroundColor);
              if (fill[3] > 0) layers.push(fill);
              if (fill[3] >= 1) break;
            }
            let base = layers.at(-1)?.[3] === 1 ? layers.pop()!.slice(0, 3) : pixel(getComputedStyle(document.body).backgroundColor).slice(0, 3);
            for (const layer of layers.reverse()) base = base.map((v, i) => layer[i] * layer[3] + v * (1 - layer[3]));
            return base;
          };
          const out: string[] = [];
          for (const element of document.querySelectorAll<HTMLElement>('body *')) {
            if (![...element.childNodes].some(node => node.nodeType === 3 && node.textContent!.trim())) continue;
            const style = getComputedStyle(element);
            const box = element.getBoundingClientRect();
            if (box.width === 0 || box.height === 0 || style.visibility === 'hidden' || Number(style.opacity) === 0) continue;
            if (element.closest(':disabled, [aria-disabled="true"], [hidden], .dev-swatches')) continue;
            const color = pixel(style.color);
            if (color[3] === 0) continue;   // text drawn by a gradient (the thinking shimmer)
            const back = background(element);
            const front = color.slice(0, 3).map((v, i) => v * color[3] + back[i] * (1 - color[3]));
            const [hi, lo] = [lum(front), lum(back)].sort((a, b) => b - a);
            const ratio = (hi + .05) / (lo + .05);
            const size = parseFloat(style.fontSize), bold = Number(style.fontWeight) >= 700;
            const needed = size >= 24 || (bold && size >= 18.66) ? 3 : 4.5;
            if (ratio < needed - 0.01) out.push(`${element.tagName.toLowerCase()}.${element.className} "${element.textContent!.trim().slice(0, 40)}" ${ratio.toFixed(2)} < ${needed}`);
          }
          return out;
        });
        shortfalls.push(...found.map(item => `${screen.name} ${theme}: ${item}`));
      }
    }
    mkdirSync(dir, { recursive: true });
    writeFileSync(join(dir, 'contrast-audit.json'), JSON.stringify(shortfalls, null, 2));
    expect(shortfalls).toEqual([]);
  });
}
