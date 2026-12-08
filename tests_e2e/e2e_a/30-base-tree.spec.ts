/** Lane A: the tree 639414e9 had no backend route `POST /api/workspaces/{ws}/composition/build-card/refresh`
 * (it lived on branch brain/p11-selftest-20261017, commit 5bb109d7), although the UI calls it. This spec recorded what a person sees.
 * Since the integration a9caf995 the route is in the tree, so this spec skips itself ("this stack has the refresh route"): it only matters when
 * the harness is pointed at an older tree (E2E_A_TREE). */
import { test, expect, pendingCard, only, shotTall } from './lib';
import type { Page } from './lib';

const approvalCard = (page: Page) => page.getByRole('region', { name: 'Approval request' });

test('B01 without the refresh route a changed choice leaves a stale card that can still be approved and then builds nothing', async ({ page, api, signedIn, shot, request }, info) => {
  only(info, 'desktop-en', 'phone-en');
  const probe = await request.post(`${process.env.E2E_A_APP ?? 'http://127.0.0.1:18210'}/api/workspaces/ws_000000000000/composition/build-card/refresh`,
    { headers: { Authorization: 'Bearer x' } });
  test.skip(probe.status() !== 404 || (await probe.text()).includes('unknown workspace'), 'this stack has the refresh route: nothing to record');
  await signedIn(page);
  const { ws, approval } = await pendingCard(api);
  await page.goto(`/workspaces/${ws}/agent/design`);
  const card = approvalCard(page);
  await expect(card).toBeVisible({ timeout: 30_000 });
  const refresh = page.waitForResponse(r => r.url().includes('/composition/build-card/refresh'));
  await card.getByRole('radio', { name: /Your team/ }).check();
  const answer = await refresh;
  expect(answer.status(), 'the route is missing: Not Found').toBe(404);
  await expect.soft(card.getByRole('alert')).toContainText(/no build card is waiting|Your choice is saved/i, { timeout: 15_000 });
  await card.getByRole('alert').scrollIntoViewIfNeeded();
  await shot('b01-base-refresh-404-message');
  const state = await api.pendingBuild(ws);
  expect.soft(state.revision, 'the host never moved the approval on').toBe(approval.revision);
  expect.soft(JSON.parse(state.description).card.audience.value, 'the waiting card still says "customers" although "team" was chosen').toBe('customer');
  await shotTall(shot, 'b01-base-stale-card', card);
  // a reload offers the old card with Approve enabled: the person approves what they believe is their choice
  await page.reload();
  await expect(approvalCard(page)).toBeVisible({ timeout: 30_000 });
  await expect.soft(approvalCard(page).getByRole('button', { name: 'Approve and build' }), 'the old card can be approved').toBeEnabled();
  await approvalCard(page).getByRole('button', { name: 'Approve and build' }).click();
  await expect.soft(page.getByText('You approved building your agent.')).toBeVisible({ timeout: 20_000 });
  await expect(page.getByRole('button', { name: 'Stop', exact: true })).toHaveCount(0, { timeout: 60_000 });
  await expect.soft(page.getByText(/I did not build it/), 'the client approved, and nothing was built').toBeVisible({ timeout: 30_000 });
  const bp = await api.blueprint(ws);
  expect.soft(bp.steps.find((s: any) => s.key === 'build').state, 'no build exists after the approval').not.toBe('verified');
  await shot('b01-base-approved-nothing-built');
});
