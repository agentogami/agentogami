import { expect, test } from '@playwright/test';
import type { Page } from '@playwright/test';

const tile = (key: string, state = 'verified') => ({ key, state, summary: `${key} summary`, explanation: `${key} explanation`, origin: 'Saved design', evidence: null, action: null });
const blueprint = (live: { state: string; summary: string }) => ({ source_hash: null, spec_hash: null, build_identity: null, changed_since_build: false,
  tiles: ['purpose', 'knowledge', 'connections', 'actions', 'guardrails', 'model'].map(key => tile(key)),
  steps: [{ key: 'describe', state: 'verified', summary: 'ok' }, { key: 'design', state: 'verified', summary: 'ok' }, { key: 'build', state: 'verified', summary: 'ok' },
    { key: 'test', state: 'verified', summary: '11 of 11 test questions passed.' }, { key: 'live', ...live }],
  ready_count: 6, missing: [], attention_count: 0, fingerprint: 'sha256:' + 'b'.repeat(64) });
// on a server that does not start agents a Go live click is a request; the step says so and asks for nothing more.
const drafted = { state: 'drafted', summary: 'Go live requested — this server does not start agents yet.' };
const verified = { state: 'verified', summary: 'Your agent is live: Orders helper · Version 1.' };

async function host(page: Page, start: { state: string; summary: string }) {
  let live = start;
  const writes: string[] = [];
  page.on('request', request => { if (request.method() !== 'GET') writes.push(new URL(request.url()).pathname); });
  await page.route('**/api/workspaces/ws1/events**', route => route.abort());
  await page.route('**/api/workspaces/ws1/blueprint', route => route.fulfill({ json: blueprint(live) }));
  return { writes, set: (next: { state: string; summary: string }) => { live = next; } };
}

test('T05.26 /  a requested Go live says this server does not start agents, asks for no receipt; Live turns only from the records, celebrates once and links to Try', async ({ page }) => {
  const records = await host(page, drafted);
  await page.goto('/e2e/designer-cards.html?card=blueprint');
  await expect(page.getByRole('list', { name: 'Agent stages' })).toContainText('Go live requested — this server does not start agents yet.');
  await expect(page.getByRole('form', { name: 'Delivery receipt' })).toHaveCount(0);   // no dead-end receipt form
  await expect(page.getByText('Receipt from packaging')).toHaveCount(0);
  await expect(page.getByText('Your agent is live — try it')).toHaveCount(0);
  records.set(verified);                                                              // the host's records now say live
  await page.getByRole('button', { name: 'Refresh blueprint' }).click();
  await expect(page.getByText('Your agent is live — try it')).toBeVisible();
  await expect(page.getByRole('status').filter({ hasText: 'Your agent is live' })).toHaveAttribute('data-celebrate', 'true');
  await expect(page.getByRole('link', { name: 'Try it' })).toHaveAttribute('href', '/workspaces/ws1/agent/try');
  expect(records.writes).toEqual([]);                                                 // the page wrote nothing
});

test('T05.26 an agent that is already live on load shows the line without replaying the celebration', async ({ page }) => {
  await host(page, verified);
  await page.goto('/e2e/designer-cards.html?card=blueprint');
  await expect(page.getByText('Your agent is live — try it')).toBeVisible();
  await expect(page.getByRole('status').filter({ hasText: 'Your agent is live' })).toHaveAttribute('data-celebrate', 'false');
});

test('T05.26 reduced motion turns the celebration into a static line', async ({ page }) => {
  await page.emulateMedia({ reducedMotion: 'reduce' });
  const records = await host(page, drafted);
  await page.goto('/e2e/designer-cards.html?card=blueprint');
  await expect(page.getByRole('list', { name: 'Agent stages' })).toContainText('Go live requested');
  records.set(verified);
  await page.getByRole('button', { name: 'Refresh blueprint' }).click();
  const line = page.getByRole('status').filter({ hasText: 'Your agent is live' });
  await expect(line).toHaveAttribute('data-celebrate', 'true');
  expect(await line.evaluate(node => getComputedStyle(node).animationName)).toBe('none');
});

test('T05.26 an agent that is not delivered is not live', async ({ page }) => {
  await host(page, { state: 'unavailable', summary: 'Not live yet.' });
  await page.goto('/e2e/designer-cards.html?card=blueprint');
  await expect(page.getByRole('list', { name: 'Agent stages' })).toContainText('Not live yet.');   // quick win 7 (UI review 2026-11-29): the host's plainer sentence
  await expect(page.getByText('Your agent is live — try it')).toHaveCount(0);
  await expect(page.getByRole('form', { name: 'Delivery receipt' })).toHaveCount(0);
});
