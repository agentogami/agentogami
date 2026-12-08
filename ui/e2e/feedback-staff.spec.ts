import { expect, test, type Page } from '@playwright/test';
import { visibleTextProblems } from '../src/components/ui/plain-words.mjs';

// 05.55 F4: the staff Flag button and the per-agent feedback switch. The host is mocked at the network edge; what the
// spec pins is what the components send and what a person reads: plain words, no run id, phone width, both themes, right to left.
const RUN = 'run_0123456789abcdef0123456789abcdef';
const WORKSPACE = 'ws_0123456789ab';

type Call = { method: string; url: string; body: unknown };
async function host(page: Page, answers: { flag?: [number, unknown]; settings?: unknown[]; settingsStatus?: number; put?: [number, unknown] }) {
  const calls: Call[] = [];
  const queue = [...(answers.settings ?? [{ deployment: true, effective: true }])];
  await page.route('**/api/feedback/**', async route => {
    const request = route.request();
    const path = new URL(request.url()).pathname;
    calls.push({ method: request.method(), url: request.url(), body: request.postData() ? JSON.parse(request.postData()!) : null });
    if (path.endsWith('/flag')) { const [status, json] = answers.flag ?? [201, { status: 'recorded', rating: 'flag' }]; return route.fulfill({ status, json }); }
    if (request.method() === 'PUT') { const [status, json] = answers.put ?? [200, { scope: 'x', enabled: true, revision: 1 }]; return route.fulfill({ status, json }); }
    if (answers.settingsStatus) return route.fulfill({ status: answers.settingsStatus, json: { detail: 'x' } });
    return route.fulfill({ json: queue.length > 1 ? queue.shift() : queue[0] });
  });
  return calls;
}

test.describe('the staff Flag', () => {
  test('flags a finished answer with a note, in plain words and without showing the run id', async ({ page }) => {
    const calls = await host(page, {});
    await page.goto('/e2e/feedback-staff.html');
    await page.getByRole('button', { name: 'Flag this answer' }).click();
    await page.getByLabel('What was wrong? (optional)').fill('It quoted the old refund window.');
    await page.getByRole('button', { name: 'Flag', exact: true }).click();
    await expect(page.getByText('Flagged. You can review it with the other flagged answers.')).toBeVisible();
    expect(calls.filter(call => call.method === 'POST')).toEqual([{ method: 'POST', url: expect.stringContaining('/api/feedback/flag'),
      body: { message_id: RUN, comment: 'It quoted the old refund window.' } }]);
    expect(visibleTextProblems(await page.locator('body').innerText(), [RUN])).toEqual([]);
  });

  test('a flag needs no note, and cancel sends nothing', async ({ page }) => {
    const calls = await host(page, {});
    await page.goto('/e2e/feedback-staff.html');
    await page.getByRole('button', { name: 'Flag this answer' }).click();
    await page.getByRole('button', { name: 'Cancel' }).click();
    await expect(page.getByRole('button', { name: 'Flag this answer' })).toBeVisible();
    expect(calls.filter(call => call.method === 'POST')).toEqual([]);
    await page.getByRole('button', { name: 'Flag this answer' }).click();
    await page.getByRole('button', { name: 'Flag', exact: true }).click();
    await expect(page.getByRole('status').filter({ hasText: 'Flagged' })).toBeVisible();
    expect(calls.find(call => call.method === 'POST')!.body).toEqual({ message_id: RUN });
  });

  for (const [name, answer, words] of [
    ['already in review', [409, { detail: 'this feedback is already in review' }], 'This answer is already being reviewed.'],
    ['switched off', [403, { detail: 'feedback is off' }], 'Feedback is switched off for this agent.'],
    ['not staff', [403, { detail: "a flag is the client's own" }], 'Only your team’s staff can flag answers.'],
  ] as const) {
    test(`says so in words when the host answers: ${name}`, async ({ page }) => {
      await host(page, { flag: [answer[0], answer[1]] });
      await page.goto('/e2e/feedback-staff.html');
      await page.getByRole('button', { name: 'Flag this answer' }).click();
      await page.getByRole('button', { name: 'Flag', exact: true }).click();
      await expect(page.getByRole('status').filter({ hasText: words })).toBeVisible();
    });
  }

  test('a failed save keeps the note and offers another try', async ({ page }) => {
    let attempts = 0;
    await page.route('**/api/feedback/settings', route => route.fulfill({ json: { deployment: true, effective: true } }));
    await page.route('**/api/feedback/flag', route => ++attempts === 1 ? route.fulfill({ status: 500, json: { detail: 'x' } })
      : route.fulfill({ status: 201, json: { status: 'recorded', rating: 'flag' } }));
    await page.goto('/e2e/feedback-staff.html');
    await page.getByRole('button', { name: 'Flag this answer' }).click();
    await page.getByLabel('What was wrong? (optional)').fill('keep me');
    await page.getByRole('button', { name: 'Flag', exact: true }).click();
    await expect(page.getByRole('alert')).toHaveText('Your flag could not be saved. Try again.');
    await expect(page.getByLabel('What was wrong? (optional)')).toHaveValue('keep me');
    await page.getByRole('button', { name: 'Flag', exact: true }).click();
    await expect(page.getByText('Flagged.', { exact: false })).toBeVisible();
  });
});

test.describe('the feedback switch', () => {
  test('is on by default, turns the agent off and back on, and says what customers see', async ({ page }) => {
    const calls = await host(page, { settings: [{ deployment: true, effective: true }, { deployment: true, effective: false }, { deployment: true, effective: true }] });
    await page.goto(`/e2e/feedback-staff.html?workspace=${WORKSPACE}`);
    const toggle = page.getByRole('switch', { name: 'Ask customers to rate answers' });
    await expect(toggle).toBeChecked();
    await expect(page.getByText('Customers see thumbs under each answer')).toBeVisible();
    await toggle.click();
    await expect(toggle).not.toBeChecked();
    await expect(page.getByText('Customers see no thumbs and no notice.')).toBeVisible();
    await toggle.click();
    await expect(toggle).toBeChecked();
    expect(calls.filter(call => call.method === 'PUT').map(call => call.body)).toEqual([
      { scope: 'workspace', workspace_id: WORKSPACE, enabled: false }, { scope: 'workspace', workspace_id: WORKSPACE, enabled: true }]);
    expect(calls.find(call => call.method === 'GET')!.url).toContain(`workspace_id=${WORKSPACE}`);
  });

  test('without a workspace it is the whole deployment, and a deployment that is off says so on an agent', async ({ page }) => {
    const calls = await host(page, { settings: [{ deployment: true, effective: true }, { deployment: false, effective: false }] });
    await page.goto('/e2e/feedback-staff.html');
    await page.getByRole('switch').click();
    await expect(page.getByRole('switch')).not.toBeChecked();
    expect(calls.find(call => call.method === 'PUT')!.body).toEqual({ scope: 'deployment', enabled: false });
    await page.unrouteAll({ behavior: 'ignoreErrors' });
    await host(page, { settings: [{ deployment: false, effective: false }] });
    await page.goto(`/e2e/feedback-staff.html?workspace=${WORKSPACE}`);
    await expect(page.getByText('Feedback is switched off for the whole deployment, so this agent shows none.')).toBeVisible();
  });

  test('non-staff are told, and a read failure can be retried', async ({ page }) => {
    await host(page, { settingsStatus: 403 });
    await page.goto('/e2e/feedback-staff.html');
    await expect(page.getByText('Only your team’s staff can change this.')).toBeVisible();
    await expect(page.getByRole('switch')).toHaveCount(0);
    await page.unrouteAll({ behavior: 'ignoreErrors' });
    let attempts = 0;
    await page.route('**/api/feedback/settings', route => ++attempts === 1 ? route.fulfill({ status: 500, json: { detail: 'x' } })
      : route.fulfill({ json: { deployment: true, effective: true } }));
    await page.goto('/e2e/feedback-staff.html');
    await page.getByRole('button', { name: 'Try again' }).click();
    await expect(page.getByRole('switch')).toBeChecked();
  });

  test('a failed save says so and leaves the switch as the host has it', async ({ page }) => {
    await host(page, { put: [500, { detail: 'x' }] });
    await page.goto('/e2e/feedback-staff.html');
    await page.getByRole('switch').click();
    await expect(page.getByRole('alert')).toHaveText('The change could not be saved. Try again.');
    await expect(page.getByRole('switch')).toBeChecked();
  });
});

for (const theme of ['light', 'dark'] as const) {
  for (const dir of ['ltr', 'rtl'] as const) {
    test(`both controls fit a phone, no sideways scroll, plain words (${theme}, ${dir})`, async ({ page }, info) => {
      const errors: string[] = [];
      page.on('pageerror', error => errors.push(error.message));
      await host(page, {});
      await page.addInitScript(value => localStorage.setItem('agentogami_theme', value), theme);
      await page.emulateMedia({ colorScheme: theme });
      await page.setViewportSize({ width: 390, height: 844 });
      await page.goto(`/e2e/feedback-staff.html?workspace=${WORKSPACE}&dir=${dir}`);
      await page.getByRole('button', { name: 'Flag this answer' }).click();
      await expect(page.getByRole('switch')).toBeHidden();                       // on a phone the switch is under its fold (Phase B, B6) ...
      await page.locator('.feedback-fold button').click();
      await expect(page.getByRole('switch')).toBeVisible();                      // ... and is there when it is open
      expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), 'sideways scroll').toBe(true);
      expect(visibleTextProblems(await page.locator('body').innerText(), [RUN, WORKSPACE])).toEqual([]);
      await page.screenshot({ path: info.outputPath(`staff-${theme}-${dir}.png`), fullPage: true });
      expect(errors).toEqual([]);
    });
  }
}
