// Lane B step 1 (inspector half): the run inspector. For a client it is the Advanced view's Activity tab ("What the brain did": each
// step with its tool, input and result previews and duration, redacted by the host); for the operator it is
// GET /api/runs/{id}/inspect, which only the operator scope may call. Simple view shows none of this, and a view never changes
// what a person may do.
import { expect, test } from '@playwright/test';
import { Api, UI, finish, gw, makeTask, openDesign, openPage, say, shot, sleep, stepper, uniq } from './lib';

test('1.7 the run inspector: Advanced Activity for the client, /inspect for the operator only', async ({ browser }) => {
  const failures: string[] = [];
  const page = await openPage(browser, { vp: 'desktop', lang: 'en' });
  const step = stepper(() => page, failures);
  const api = new Api('owner');
  const ws = await api.workspace();
  const task = await makeTask(api, ws, uniq('i'));
  const tag = uniq('v');
  const secret = 'sk-ant-api03-FAKEFAKEFAKEFAKEFAKEFAKE0123456789abcdef';
  await gw.script(`#${tag}`, `[[tool research_search {"query":"coffee price ${secret} and a normal query"}]] [[tool run_code {"task":"${task}","code":"import time\\ntime.sleep(2)\\nprint('inspected')"}]] [[say Both steps are done.]]`);
  await openDesign(page, api, { mode: 'work', ws });
  await say(page, `Please check two things #${tag}`);
  await expect(page.locator('.designer-conversation')).toContainText('Both steps are done.', { timeout: 60_000 });
  const run = (await api.get(`/api/workspaces/${ws}/brain/transcript`)).latest_run_id;

  await step('1.7a', 'Simple view: no Activity tab, no Copy ID, no raw tool names in the cards', async () => {
    const tabs = await page.locator('nav[aria-label="Agent tabs"]').innerText();
    expect(tabs).not.toMatch(/Activity|Checks|Files/);
    expect(await page.getByRole('button', { name: /Copy ID/i }).count()).toBe(0);
    const card = page.locator('[aria-label="Designer response"]').last();
    await card.locator('.run-activity-details summary').click();
    const text = await card.locator('ul[aria-label="Tool activity"]').innerText();
    expect(text, 'raw tool names stay out of Simple view').not.toMatch(/research_search|run_code/);
    return { shots: [await shot(page, '1.7-simple-view-desktop-en')] };
  });
  await step('1.7b', 'Advanced view adds Files, Checks and Activity; Activity lists both steps with input and result previews and durations', async () => {
    await page.getByRole('button', { name: 'User menu' }).click();
    await page.locator('select[aria-label="View"]').selectOption('advanced');
    await page.keyboard.press('Escape');
    await page.getByRole('link', { name: 'Activity' }).click();
    await expect(page.getByRole('heading', { name: 'What the brain did' })).toBeVisible({ timeout: 30_000 });
    const steps = page.locator('ol[aria-label="Steps"] > li');
    await expect(steps).toHaveCount(2, { timeout: 30_000 });
    const text = await page.locator('ol[aria-label="Steps"]').innerText();
    expect(text).toContain('research_search');
    expect(text).toContain('run_code');
    expect(text, 'a secret in a tool input is redacted in the preview').not.toContain('FAKEFAKE');
    expect(text).toMatch(/\d+s/);
    expect(await page.getByRole('button', { name: /Copy ID/i }).count(), 'Advanced adds Copy ID actions').toBeGreaterThan(0);
    return { note: text.replace(/\n+/g, ' | ').slice(0, 240), shots: [await shot(page, '1.7-advanced-activity-desktop-en')] };
  });
  await step('1.7c', 'Advanced view only shows more: the same person still cannot call /inspect, and the operator can', async () => {
    const mine = await fetch(`${(api as any).base}/api/runs/${run}/inspect`, { headers: { Authorization: `Bearer ${(await import('./lib')).token('owner')}` } });
    expect([403, 404], `a client calling /inspect got ${mine.status}`).toContain(mine.status);
    const ops = new Api('ops');
    const inspection = await ops.get(`/api/runs/${run}/inspect`);
    const text = JSON.stringify(inspection);
    expect(text).toContain('run_code');
    expect(text, 'the operator inspection holds no secret value').not.toContain('FAKEFAKE');
    return { note: `client -> ${mine.status}; operator sees ${text.length} bytes: keys ${Object.keys(inspection).join(', ')}` };
  });
  await step('1.7d', 'the operator area opens for the operator token and not for a client', async () => {
    const opsPage = await openPage(browser, { vp: 'desktop', lang: 'en', who: 'ops' });
    await opsPage.goto(`${UI}/admin`);
    await expect(opsPage.getByText(/Overview|Tenants/).first()).toBeVisible({ timeout: 30_000 });
    const s = await shot(opsPage, '1.7-operator-area-desktop-en');
    await opsPage.context().close();
    await page.goto(`${UI}/admin`);
    await sleep(2000);
    const body = await page.locator('main').innerText();
    expect(body, 'a client sees no operator sections').not.toMatch(/Usage & spend|Audit/);
    return { shots: [s, await shot(page, '1.7-operator-area-hidden-for-client-desktop-en')] };
  });
  finish(failures);
  await page.context().close();
});
