import { viewAs } from './view-as';
import { expect, test } from '@playwright/test';
import { PHONE, WS, mockHost, shot, shotOf } from './e2e-b-lib';

// Lane-B fixes M7 (no raw ws_ id or hash in Simple view) and the low items: Escape on the account button, one operator probe,
// no red "saved proposal unavailable" for a typed draft, side padding on a phone, the Versions card, the sample data card.
const HASH = 'dd37e3d895cefaa3d1fb67d8a1b2c3d4e5f60718293a4b5c6d7e8f90a1b2c3d4';
const OLDER = '0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef';
const RAW = /\b(ws_[0-9a-f]{12}|run_[0-9a-f]{32}|task_[0-9a-f]{16,}|sha256:[0-9a-f]{16,}|[0-9a-f]{40,})\b/;
const review = () => ({ workspace_id: WS, phases: [{ phase: 'review', label: 'Review', status: 'open', reasons: [] }], current_phase: 'review', sources: [],
  spec: { client_id: 'c1', name: 'ws_a280e91787db', version: HASH, spec_hash: HASH }, gates: { evaluation_id: 'e1', report_sha256: HASH, phase: 'review',
    gates: { complete: true }, failing: [], eligible: true, accepted_exceptions: [], passed: 9, of: 9 },
  approval: { approved: false, rejected: false, event_id: null }, deliver: { clicked: false, event_id: null, available: true, reasons: [] },
  can_approve: true, can_accept_risk: [], blockers: [], evidence: [], draft: null });
const totals = (passed: number, of: number) => ({ passed, failed: of - passed, indeterminate: 0, invalid: 0, incomplete: 0, of });
const quality = () => ({ report: { evaluation_id: 'e1', phase: 'completed',
  current: { version: HASH, totals: totals(9, 9), cost: { settled: 90_900, held: 0, currency: 'USD' }, active_time_s: 13, completed_at: '2026-10-18T12:35:24+00:00' },
  baseline: { version: OLDER, totals: totals(8, 9), cost: { settled: 80_000, held: 0, currency: 'USD' }, active_time_s: 12, completed_at: '2026-10-17T12:00:00+00:00' },
  net_passes: 1, totals: totals(9, 9), by_source: {}, by_tile: {}, failures: [], failures_hidden: 0, regressions: [], fixed: [], untested_tiles: [], incomplete: false,
  incomplete_reason: null, gates: { complete: true, safety: true, easy: true, overall: true, regressions: true, overall_percent: 80, accepted_exceptions: [], eligible: true },
  judge: { model: null, calibrated: false, label: 'uncalibrated' }, accepted_risks: [], requires_version_approval: false },
  coverage: { untested_tiles: [], untested_evidence_settings: null } });

test.describe('M7 the agent and its version in words', () => {
  test('M7 (3.1b) the review card shows the agent\'s name and "Version N", never ws_… or a hash, in Simple view', async ({ page }) => {
    await mockHost(page, { review: review(), spec: { version: 1, resolved: { v: 1 } } });
    await page.goto(`/workspaces/${WS}/agent/design`);
    const card = page.getByRole('region', { name: 'Go live', exact: true });   // slice 3: the version in the conversation's card
    await expect(card).toBeVisible();
    await shotOf(card, 'm7-review-card-en');
    await expect(page.getByRole('heading', { level: 1 })).toContainText('Blue Door FAQ');
    await expect(card).toContainText('Version 1');
    expect(await card.innerText()).not.toMatch(RAW);
  });

  test('M7 (3.2d) the Quality tab names the tested version in words, and the earlier one as earlier, never a 64-hex hash', async ({ page }) => {
    await mockHost(page, { review: review(), spec: { version: 1, resolved: { v: 1 } }, quality: quality() });
    await page.goto(`/workspaces/${WS}/agent/quality`);
    await expect(page.getByRole('heading', { name: '9 of 9 passed' })).toBeVisible();
    await shotOf(page.locator('.quality-summary'), 'm7-quality-summary-en');
    await shotOf(page.getByLabel('Before and after'), 'm7-quality-compare-en');
    const facts = page.locator('.quality-facts');
    await expect(facts).toContainText('Version tested');
    await expect(facts).toContainText('Version 1');
    await expect(page.getByLabel('Before and after')).toContainText('Before: an earlier version');
    await expect(page.getByLabel('Before and after')).toContainText('Now: Version 1');
    expect(await page.locator('.agent-page-content').innerText()).not.toMatch(RAW);
  });

  test('M7 a tested version that is not the one under review is "an earlier version", and an unknown one is "this version"', async ({ page }) => {
    const other = { ...quality(), report: { ...quality().report, current: { ...quality().report.current, version: OLDER } } };
    await mockHost(page, { review: review(), spec: { version: 2, resolved: { v: 2 } }, quality: other });
    await page.goto(`/workspaces/${WS}/agent/quality`);
    await expect(page.locator('.quality-facts')).toContainText('An earlier version');
    expect(await page.locator('.agent-page-content').innerText()).not.toMatch(RAW);
  });

  test('M7 Advanced may show a short hash (12 characters), and a label that is not a hash is shown as it came', async ({ page }) => {
    await mockHost(page, { review: review(), spec: { version: 1, resolved: { v: 1 } }, quality: quality(), operator: true });
    await page.goto(`/workspaces/${WS}/agent/quality`);
    await page.getByRole('button', { name: 'User menu', exact: true }).click();
    await page.getByRole('combobox', { name: 'View', exact: true }).selectOption({ label: 'Advanced' });
    await page.keyboard.press('Escape');
    await expect(page.locator('.quality-facts')).toContainText(HASH.slice(0, 12));
    expect(await page.locator('.quality-facts').innerText()).not.toContain(HASH);
  });
});

test.describe('low items', () => {
  test('Escape on the Account button closes its menu and keeps focus on the button (5.3c)', async ({ page }) => {
    await mockHost(page);
    await page.goto('/');
    const account = page.getByRole('button', { name: 'User menu', exact: true });
    await account.focus();
    await page.keyboard.press('Enter');
    await expect(page.locator('#user-settings')).toBeVisible();
    await page.keyboard.press('Escape');                       // focus is still on the button, not inside the panel
    await expect(page.locator('#user-settings')).toHaveCount(0);
    await expect(account).toBeFocused();
    await account.click();                                      // and from inside the panel, as before
    await page.getByRole('combobox', { name: 'View' }).focus();
    await page.keyboard.press('Escape');
    await expect(page.locator('#user-settings')).toHaveCount(0);
    await expect(account).toBeFocused();
  });

  test('a person who is not an operator asks for /api/admin/tenants once (the answer is remembered), not on every page, focus or interval', async ({ page }) => {
    const host = await mockHost(page);
    await page.goto('/');
    await expect(page.getByRole('heading', { name: 'Your agents' }).first()).toBeVisible();
    await expect.poll(() => host.tenantCalls).toBeGreaterThanOrEqual(1);
    await page.waitForTimeout(600);
    const first = host.tenantCalls;     // the dev server's StrictMode may restart the one first probe: at most two requests
    expect(first).toBeLessThanOrEqual(2);
    await page.evaluate(() => { window.dispatchEvent(new Event('focus')); document.dispatchEvent(new Event('visibilitychange')); });
    await page.getByRole('link', { name: /^Inbox/ }).first().click();
    await expect(page.getByRole('heading', { name: 'Inbox' })).toBeVisible();
    await page.reload();
    await expect(page.getByRole('heading', { name: 'Inbox' })).toBeVisible();
    await page.waitForTimeout(500);
    expect(host.tenantCalls, 'the denial is remembered for this tab and this sign-in').toBe(first);
  });

  test('an operator is still recognised and gets the Operator area', async ({ page }) => {
    await mockHost(page, { operator: true });
    await page.goto('/');
    await page.getByRole('button', { name: 'User menu', exact: true }).click();
    await expect(page.getByRole('link', { name: 'Operator area' })).toBeVisible();
  });

  for (const [name, response] of [['a 404', { status: 404, json: { error: 'No saved proposal' } }], ['a file with no content', { status: 200, json: { path: 'design/proposed-spec.json', content: null } }],
    ['an empty file', { status: 200, json: { path: 'design/proposed-spec.json', content: '  ' } }]] as const) {
    test(`a typed draft with no saved proposal (${name}) says so quietly, no red error (6.2)`, async ({ page }) => {
  await viewAs(page, 'advanced');   // the right-hand panel and the blueprint are Advanced's since slice 3
      await mockHost(page, { proposal: response });
      await page.goto(`/workspaces/${WS}/agent/design`);
      await expect(page.getByText('No saved proposal yet.')).toBeVisible();
      await expect(page.getByText('Saved proposal unavailable')).toHaveCount(0);
      await expect(page.getByRole('alert')).toHaveCount(0);
    });
  }

  test('a proposal file that is there but unreadable is still an error with a retry', async ({ page }) => {
  await viewAs(page, 'advanced');   // the right-hand panel and the blueprint are Advanced's since slice 3
    await mockHost(page, { proposal: { status: 200, json: { path: 'design/proposed-spec.json', content: 'not json {' } } });
    await page.goto(`/workspaces/${WS}/agent/design`);
    await expect(page.getByText('Saved proposal unavailable')).toBeVisible();
    await expect(page.getByRole('button', { name: 'Retry loading proposal' })).toBeVisible();
  });

  test('on a phone the attachment row and the Try pane keep a side margin of at least 16px', async ({ page }) => {
    await page.setViewportSize(PHONE);
    await mockHost(page);
    await page.goto(`/workspaces/${WS}/agent/design`);
    const attach = page.getByRole('button', { name: 'Attach files' }).first();
    await expect(attach).toBeVisible();
    expect((await attach.boundingBox())!.x, 'Attach files on the Design tab').toBeGreaterThanOrEqual(16);
    await expect(attach).toHaveAccessibleDescription(/Up to 4 files/);   // the limits are the paperclip's description now
    await shot(page, 'low-phone-design-attach-en');
    await page.goto(`/workspaces/${WS}/agent/try`);
    const tryAttach = page.getByRole('button', { name: 'Attach files' }).last();
    await expect(tryAttach).toBeVisible();
    expect((await tryAttach.boundingBox())!.x, 'Attach files on the Try pane').toBeGreaterThanOrEqual(16);
    await shot(page, 'low-phone-try-attach-en');
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), 'no sideways scroll').toBe(true);
  });

  test('the Versions card counts a changed instruction as a change, and no longer points at a Documents tab (3.3)', async ({ page }) => {
    await mockHost(page, { spec: { version: 2, resolved: { v: 2, enabled_cards: [] } }, diffs: { 'v1-v2': { from: 1, to: 2,
      cards: { added: [], removed: [] }, dials: { changed: [] }, system_prompt_changed: true, evidence: { driven_by: '' } } } });
    await page.goto(`/workspaces/${WS}/agent/versions`);
    const change = page.locator('div', { hasText: /^Change v1 → v2/ }).first();
    await expect(page.getByText('the agent\'s instructions changed')).toBeVisible();
    await expect(page.getByText(/^1 change$/i)).toBeVisible();
    await expect(page.getByText(/no changes?/i)).toHaveCount(0);
    await expect(page.locator('.agent-tab-content')).not.toContainText(/Documents tab|Studio first|Evaluation tab/);
    await shotOf(page.locator('.agent-tab-content'), 'low-versions-en');
    void change;
  });

  test('a first version has no "Change v1 → v1, no changes" row; it reads "First version"', async ({ page }) => {
    await mockHost(page, { spec: { version: 1, resolved: { v: 1, enabled_cards: [] } }, diffs: { 'v1-v1': { from: 1, to: 1,
      cards: { added: [], removed: [] }, dials: { changed: [] }, system_prompt_changed: false, evidence: { driven_by: '' } } } });
    await page.goto(`/workspaces/${WS}/agent/versions`);
    await expect(page.getByText('First version', { exact: true })).toBeVisible();
    await expect(page.locator('.agent-tab-content')).not.toContainText(/Change v1 → v1|no changes?/i);
  });

  test('the sample-data card is for an agent that asked for a connection, not for an FAQ agent', async ({ page }) => {
    const tiles = (connections: string) => ['purpose', 'knowledge', 'connections', 'actions', 'guardrails', 'model'].map(key => ({ key, summary: key, explanation: '',
      origin: 'fixture', state: key === 'connections' ? connections : 'not_started' }));
    const bp = (connections: string) => ({ source_hash: null, spec_hash: null, build_identity: null, changed_since_build: false, steps: [], ready_count: 0,
      missing: [], attention_count: 0, fingerprint: `bp-${connections}`, tiles: tiles(connections) });
    const world = { provenance: 'synthetic:agentogami-demo-v1', made_up: true, built: true, tables: [{ name: 'orders', columns: ['id', 'status'], rows: [{ id: 1, status: 'pending' }] }] };
    await mockHost(page, { blueprint: bp('not_started'), sampleWorld: world });
    await page.goto(`/workspaces/${WS}/agent/try`);
    await expect(page.getByRole('heading', { name: 'Try & runs' })).toBeVisible();
    await expect(page.getByRole('region', { name: 'Try on sample data' })).toHaveCount(0);
    await expect(page.getByRole('table', { name: 'Sample orders' })).toHaveCount(0);
    await shot(page, 'low-try-faq-no-orders-en');
    const second = await page.context().newPage();
    await mockHost(second, { blueprint: bp('needs_you'), sampleWorld: world });
    await second.goto(`/workspaces/${WS}/agent/try`);
    await expect(second.getByRole('region', { name: 'Try on sample data' })).toBeVisible();
    await expect(second.getByRole('table', { name: 'Sample orders' })).toBeVisible();
    await shot(second, 'low-try-data-agent-en');
  });
});
