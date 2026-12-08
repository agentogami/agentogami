import { expect, test } from '@playwright/test';
import { PHONE, WS, mockHost, persian, runResult, shot } from './e2e-b-lib';

// a turn that stopped because an action's outcome is unknown asks the person what happened. The answer names the digest
// of the action shown, nothing is sent again, and the same run continues once every action is answered.
const design = `/workspaces/${WS}/agent/design?brain_run=run-1`;
const UNKNOWN = [{ op_id: 'op-1', run_id: 'run-1', tool: 'send_email', description: 'Send the weekly report to ana@example.com',
  destination: 'email', digest: 'a'.repeat(64), status: 'unknown', resolution: null }];

async function stuck(page: import('@playwright/test').Page) {
  const host = await mockHost(page);
  host.run = runResult({ run_id: 'run-1', status: 'needs_reconciliation' });
  const answers: unknown[] = [];
  await page.route(url => url.pathname === '/api/runs/run-1/unknown', route => route.fulfill({ json: UNKNOWN }));
  await page.route(url => url.pathname === '/api/operations/op-1/resolve', route => {
    answers.push(route.request().postDataJSON());
    return route.fulfill({ json: { ...UNKNOWN[0], status: 'resolved', resolution: 'not_applied' } });
  });
  return { host, answers };
}

for (const viewport of [{ width: 1440, height: 1000 }, PHONE]) {
  test(`the person says an unknown action did not happen, and the same run continues (${viewport.width})`, async ({ page }) => {
    await page.setViewportSize(viewport);
    const { host, answers } = await stuck(page);
    await page.goto(design);
    const card = page.getByRole('group', { name: "An action's outcome is unknown" });
    await expect(card).toContainText('We could not confirm whether this happened: Send the weekly report to ana@example.com');
    await expect(card).toContainText('Check email.');
    await shot(page, `unknown-outcome-${viewport.width}-en`);
    expect(host.resumes).toBe(0);
    await card.getByRole('button', { name: 'It did not happen' }).click();
    await expect.poll(() => host.resumes).toBe(1);
    expect(answers).toEqual([{ resolution: 'not_applied', digest: 'a'.repeat(64) }]);
    expect(host.posts).toEqual([]);   // nothing was started or sent again
  });
}

test('the same card in Persian reads right to left with the action kept as written', async ({ page }) => {
  await persian(page);
  const { host, answers } = await stuck(page);
  await page.goto(design);
  const card = page.getByRole('group', { name: 'نتیجهٔ یک اقدام معلوم نیست' });
  await expect(card).toContainText('نتوانستیم مطمئن شویم که این انجام شد یا نه:');
  await expect(card.locator('bdi').first()).toHaveText('Send the weekly report to ana@example.com');
  await shot(page, 'unknown-outcome-fa');
  await card.getByRole('button', { name: 'انجام شد', exact: true }).click();
  await expect.poll(() => host.resumes).toBe(1);
  expect(answers).toEqual([{ resolution: 'applied', digest: 'a'.repeat(64) }]);
});
