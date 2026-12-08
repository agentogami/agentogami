import { expect, test } from '@playwright/test';
import { gates, host, review, wid } from './agent-page-fixtures';

// Issue #111 /  (spec copy-agent section 8): the owner copies their own agent and the carried test results need their click. Host mocked at the network.
const preview = { ok: true, refusals: [], agent: 'Returns helper', spec_hash: 'a'.repeat(64), sources_digest: 'b'.repeat(64), travel_digest: 'c'.repeat(64),
  counts: { documents: 2, passages: 40 }, consent: { version: '1', language: 'en', text: 'Copy your own agent Returns helper into a new workspace in your account, with its 2 documents? The copy starts not live and separate.', sha256: 'd'.repeat(64) } };

test('the owner copies their own agent and sees it labelled Copied', async ({ page }) => {
  await host(page);
  const started: Record<string, unknown>[] = [];
  let copied = false;
  await page.route('**/api/home', route => route.fulfill({ json: { copy_enabled: true, agents: [
    { workspace_id: wid, name: 'Returns helper', status: 'ready', version: 1, spend: null },
    ...(copied ? [{ workspace_id: 'ws_abcabcabcabc', name: 'Returns helper (copy)', status: 'ready', version: 1, spend: null, copied: true }] : []),
  ] } }));
  await page.route(`**/api/workspaces/${wid}/copies/preview`, route => route.fulfill({ json: preview }));
  await page.route(`**/api/workspaces/${wid}/copies`, route => { started.push(JSON.parse(route.request().postData()!)); copied = true;
    return route.fulfill({ json: { copy_id: 'c1', state: 'published', workspace_id: 'ws_abcabcabcabc', counts: {}, published_at: null } }); });
  await page.goto('/');
  await page.getByRole('button', { name: 'Copy', exact: true }).click();
  await expect(page.getByRole('dialog')).toContainText('The copy starts not live and separate.');
  await expect(page.getByRole('dialog')).toContainText('2 documents, 40 passages');
  await page.getByRole('button', { name: 'Copy this agent' }).click();
  await expect(page.getByRole('link', { name: 'Open the copy' })).toBeVisible();
  expect(started[0]).toMatchObject({ spec_hash: preview.spec_hash, sources_digest: preview.sources_digest, travel_digest: preview.travel_digest, consent_sha256: preview.consent.sha256 });
  expect(Object.keys(started[0])).not.toContain('email');
  await page.reload();
  await expect(page.getByText('Copied', { exact: true })).toBeVisible();
});

test('a refused Preview names the reason and offers no confirm', async ({ page }) => {
  await host(page);
  await page.route('**/api/home', route => route.fulfill({ json: { copy_enabled: true, agents: [{ workspace_id: wid, name: 'Returns helper', status: 'ready', version: 1, spend: null }] } }));
  await page.route(`**/api/workspaces/${wid}/copies/preview`, route => route.fulfill({ json: { ...preview, ok: false, refusals: ['no_carryable_report'], consent: null } }));
  await page.goto('/');
  await page.getByRole('button', { name: 'Copy', exact: true }).click();
  await expect(page.getByRole('dialog')).toContainText('needs a passing self-test');
  await expect(page.getByRole('button', { name: 'Copy this agent' })).toHaveCount(0);
});

test('the dialog takes focus, keeps Tab inside, closes on Escape and gives focus back', async ({ page }) => {
  await host(page);
  await page.route('**/api/home', route => route.fulfill({ json: { copy_enabled: true, agents: [{ workspace_id: wid, name: 'Returns helper', status: 'ready', version: 1, spend: null }] } }));
  await page.route(`**/api/workspaces/${wid}/copies/preview`, route => route.fulfill({ json: preview }));
  await page.goto('/');
  const opener = page.getByRole('button', { name: 'Copy', exact: true });
  await opener.click();
  const dialog = page.getByRole('dialog');
  await expect(dialog.getByRole('button', { name: 'Copy this agent' })).toBeVisible();
  await expect.poll(() => dialog.evaluate(element => element.contains(document.activeElement))).toBe(true);
  for (let press = 0; press < 4; press += 1) {
    await page.keyboard.press('Tab');
    expect(await dialog.evaluate(element => element.contains(document.activeElement))).toBe(true);
  }
  await page.keyboard.press('Escape');
  await expect(dialog).toHaveCount(0);
  await expect(opener).toBeFocused();
});

test('without the switch the Copy button is not there', async ({ page }) => {
  await host(page);
  await page.route('**/api/home', route => route.fulfill({ json: { agents: [{ workspace_id: wid, name: 'Returns helper', status: 'ready', version: 1, spend: null }] } }));
  await page.goto('/');
  await expect(page.getByText('Returns helper').first()).toBeVisible();
  await expect(page.getByRole('button', { name: 'Copy', exact: true })).toHaveCount(0);
});

test('carried results are named and accepted by one click', async ({ page }) => {
  const carried = review({ gates: gates({ eligible: false, failing: ['Accept the carried test results'], carried: { completed_at: '2026-11-03T20:05:19Z', accepted: false }, report_sha256: 'e'.repeat(64) }), can_approve: false });
  const accepted = review({ gates: gates({ carried: { completed_at: '2026-11-03T20:05:19Z', accepted: true }, report_sha256: 'e'.repeat(64) }), can_approve: true });
  let body: Record<string, unknown> | null = null;
  await host(page, { review: carried });
  await page.route('**/api/workspaces/*/designer/review', route => route.fulfill({ json: body ? accepted : carried }));
  await page.route('**/api/workspaces/*/designer/review/carried', route => { body = JSON.parse(route.request().postData()!); return route.fulfill({ json: accepted }); });
  await page.goto(`/workspaces/${wid}/agent/design`);
  await expect(page.getByText('carried from the original agent')).toBeVisible();
  await page.getByRole('button', { name: 'Accept the carried test results' }).click();
  await expect(page.getByRole('button', { name: 'Accept the carried test results' })).toHaveCount(0);
  expect(body).toMatchObject({ report_sha256: 'e'.repeat(64) });
});

// Phase 2: an offer's own panel (recheck item 4).
const offerScreen = { offer_id: 'o1', state: 'pending', available: true, agent: 'Returns helper', documents: ['a.pdf'], with_results: true, expires_at: '2026-12-01T00:00:00+00:00',
  consent: { version: '5', language: 'en', text: 'someone@example.com wants to give you a copy of Returns helper.', sha256: 'e'.repeat(64) } };
const sentRow = (state: string) => ({ offer_id: 'o2', agent: 'Returns helper', recipient: 'r***@example.org', state, expires_at: '2026-12-01T00:00:00+00:00', created_at: '2026-11-09T00:00:00+00:00', refusal_code: null });
async function homeWithOffers(page: import('@playwright/test').Page, offers: unknown) {
  await host(page);
  await page.route('**/api/home', route => route.fulfill({ json: { copy_enabled: true, agents: [{ workspace_id: wid, name: 'Returns helper', status: 'ready', version: 1, spend: null }] } }));
  await page.route('**/api/copy-offers', route => route.fulfill({ json: offers }));
}

test('Take back is offered for an accepting offer, and the host decides', async ({ page }) => {
  await homeWithOffers(page, { received: [], sent: [sentRow('accepting')] });
  const revoked: string[] = [];
  await page.route('**/api/copy-offers/o2/revoke', route => { revoked.push(route.request().url()); return route.fulfill({ status: 409, json: { code: 'offer_being_accepted', where: null } }); });
  await page.goto('/');
  await page.getByRole('button', { name: 'Take back', exact: true }).click();
  await expect(page.getByRole('alert')).toContainText('already being accepted');
  expect(revoked).toHaveLength(1);
});

test('a stale dialog that accepts a closed offer says it can no longer be accepted', async ({ page }) => {
  await homeWithOffers(page, { received: [{ offer_id: 'o1', agent: 'Returns helper', documents: 1, state: 'pending', expires_at: '2026-12-01T00:00:00+00:00' }], sent: [] });
  await page.route(url => url.pathname === '/api/copy-offers/o1', route => route.fulfill({ json: offerScreen }));
  await page.route('**/api/copy-offers/o1/accept', route => route.fulfill({ status: 404, json: { detail: 'unknown offer' } }));
  await page.goto('/');
  await page.getByRole('button', { name: 'Review and decide', exact: true }).click();
  await page.getByRole('dialog').getByRole('button', { name: 'Accept this copy', exact: true }).click();
  await expect(page.getByRole('dialog').getByRole('alert')).toContainText('can no longer be accepted');
});
