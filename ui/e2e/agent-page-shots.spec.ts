import { expect, test, type Page } from '@playwright/test';
import { mkdirSync } from 'node:fs';
import { join } from 'node:path';
import { gates, host, KEY, live, liveNow, phase, review, wid } from './agent-page-fixtures';

// Agent page track (brief 2026-10-23): the screenshot tour of designs C and C2, 1440 and 390, dark and light, and Persian.
// Evidence only (its own config, not in the fixture run); SHOTS_DIR says where the pictures go.
const dir = process.env.SHOTS_DIR ?? join(process.cwd(), '../build/agent-page-shots');
const knowledge = { workspace_id: wid, index: 'client-knowledge', available: false, jobs: [
  { job_id: 'j1', state: 'complete', pages_read: 1, pages_skipped: [], cost: { usage_complete: true, amount: 0.004, currency: 'USD' } }], sources: [
  { source_id: 's1', source: 'Help pages (42)', kind: 'page' }, { source_id: 's2', source: 'Returns policy', kind: 'document' }, { source_id: 's3', source: 'Order lookup', kind: 'page' }] };
const history = { versions: [{ version: null, changes: [
  { part: 'prompt', what: 'Replies in Persian when the customer writes in Persian', why: 'You asked', basis: 'client', evidence: 'Reply in Persian' },
  { part: 'prompt', what: 'Asks for the order number before payment questions', why: 'You asked', basis: 'client', evidence: 'Ask for the order number' }] }] };
const failing = review({ phases: [phase('understand', 'Understand', 'passed'), phase('learn', 'Learn', 'passed'), phase('design', 'Design', 'passed'), phase('build', 'Build', 'passed'),
  phase('self_test', 'Self-test', 'passed'), phase('review', 'Review', 'failed', ['The tests do not pass; fix them or accept the risk']), phase('deliver', 'Go live', 'blocked')],
gates: gates({ eligible: false, passed: 26, of: 29, failing: ['overall'] }), can_approve: false, can_accept_risk: ['overall'], blockers: ['Not ready: too few questions passed'] });

const scenes: { name: string; path: string; mock: Parameters<typeof host>[1]; ready: (page: Page) => Promise<void>; fa?: boolean; open?: boolean }[] = [
  { name: 'agent-new', path: 'design', mock: { review: review(), live: live(), knowledge, current: { resolved: null, version: 1 } }, fa: true,
    ready: async page => { await expect(page.locator('.agent-summary .agent-steps')).toBeVisible(); } },
  { name: 'agent-improve', path: 'design', mock: { review: failing, live: liveNow({ current: false }), knowledge, history, current: { resolved: null, version: 9 } }, fa: true,
    ready: async page => { await expect(page.locator('.agent-changed')).toBeVisible(); } },
  { name: 'where-it-works', path: 'live', fa: true, mock: { review: review({ approval: { approved: true, rejected: false, event_id: 'e' }, deliver: { clicked: true, event_id: 'd', available: false, reasons: [] } }),
    live: liveNow({ snippet: `<script src="http://127.0.0.1:18470/widget.js" data-key="${KEY}" async></script>`, allowed_origins: ['http://127.0.0.1:18470'] }), current: { resolved: null, version: 2 } },
  ready: async page => { await expect(page.getByRole('article', { name: /Chat page|صفحهٔ گفتگو/ })).toBeVisible(); } },
  { name: 'more-open', path: 'versions', mock: { review: review(), live: live() }, open: true,
    ready: async page => { await page.locator('.agent-tabs-more-button').click(); await expect(page.locator('.agent-tabs-menu')).toBeVisible(); } },
];

for (const scene of scenes) for (const language of scene.fa ? ['en', 'fa'] as const : ['en'] as const) {
  test(`${scene.name} ${language}`, async ({ page }) => {
    mkdirSync(dir, { recursive: true });
    await host(page, scene.mock);
    if (language === 'fa') await page.addInitScript(() => localStorage.setItem('agentogami_studio_language', 'fa'));
    for (const width of [1440, 390] as const) for (const theme of ['dark', 'light'] as const) {
      await page.addInitScript(value => localStorage.setItem('agentogami_theme', value), theme);
      await page.emulateMedia({ colorScheme: theme, reducedMotion: 'reduce' });
      await page.setViewportSize({ width, height: width === 390 ? 844 : 900 });
      await page.goto(`/workspaces/${wid}/agent/${scene.path}`);
      await page.locator('html').evaluate((element, value) => element.setAttribute('data-theme', value), theme);
      if (width === 390 && scene.path === 'design') await page.locator('[role="tab"][aria-controls="designer-agent-pane"]').click();   // on a phone the right-hand cards are the second pane
      await scene.ready(page);
      await page.waitForTimeout(250);
      await page.screenshot({ path: join(dir, `${scene.name}-${language}-${width}-${theme}.png`), fullPage: width === 390 });
    }
  });
}
