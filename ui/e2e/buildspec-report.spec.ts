import { test, expect } from '@playwright/test';
import { installDesignReads } from './api-fixtures';

for (const [scenario, error] of [
  ['missing proposal', 'No saved workspace proposal'],
  ['writer timeout', 'Workspace writer timed out'],
  ['read refusal', 'Could not read workspace proposal'],
]) {
  test(`T05.18 an undifferentiated 400 for ${scenario} reports a check error without claiming an empty workspace`, async ({ page }) => {
    await page.route('**/v1/**', route => route.fulfill({
      json: { brain_agent_id: 'test-brain', pending: [], workspaces: [] },
    }));
    await page.route('**/api/workspaces/*/events', route => route.fulfill({
      contentType: 'text/event-stream', body: '',
    }));
    await page.route('**/api/workspaces/*/composition', route => route.fulfill({ status: 400, json: { error } }));
    await page.goto('/e2e/markdown.html?path=/workspaces/test-workspace/composition');
    await expect(page.getByText('Could not check this design', { exact: true })).toBeVisible();
    await expect(page.getByText('No saved design yet', { exact: true })).toHaveCount(0);
    await expect(page.getByRole('button', { name: 'Check saved design' })).toBeEnabled();
  });
}

test('T05.18 an edit during the initial check retires the old report before it can appear current', async ({ page }) => {
  let checks = 0;
  let releaseInitial!: () => void;
  const initialGate = new Promise<void>(resolve => { releaseInitial = resolve; });
  const oldReport = {
    source_hash: 'old-proposal', spec_hash: 'old-spec', spec_ref: null, registered: false,
    report: { ok: true, refusals: [], validation: null, composition: null },
  };
  const freshReport = {
    source_hash: 'new-proposal', spec_hash: null, spec_ref: null, registered: false,
    report: { ok: false, refusals: [{ rule: 'config', where: 'proposal', message: 'Saved edit needs a model' }],
      validation: null, composition: null },
  };
  await page.route('**/v1/**', route => route.fulfill({
    json: { brain_agent_id: 'test-brain', pending: [], workspaces: [] },
  }));
  await page.route('**/api/workspaces/*/composition', async route => {
    checks += 1;
    if (checks === 1) {
      await initialGate;
      await route.fulfill({ json: oldReport });
    } else await route.fulfill({ json: freshReport });
  });
  await page.route('**/api/workspaces/*/events', async route => {
    // Deliver the saved-edit event only after the server has copied the old proposal.
    await expect.poll(() => checks).toBe(1);
    await route.fulfill({ contentType: 'text/event-stream',
      body: 'retry: 60000\nevent: file_changed\ndata: {"seq":1,"data":{"path":"proposal.yaml"}}\n\n' });
  });
  try {
    await page.goto('/e2e/markdown.html?path=/workspaces/test-workspace/composition');
    await expect.poll(() => checks).toBe(2);
    await expect(page.getByText('Saved edit needs a model', { exact: true })).toBeVisible();
    const oldResponse = page.waitForResponse(response => response.url().endsWith('/composition')
      && response.request().method() === 'GET');
    releaseInitial();
    await oldResponse;
    await expect(page.getByText('Changes needed before building', { exact: true })).toBeVisible();
    await expect(page.getByText('Checked only · not built', { exact: true })).toHaveCount(0);
    await expect(page.getByText('Saved edit needs a model', { exact: true })).toBeVisible();
  } finally {
    releaseInitial();
  }
});

test('T05.18 the composition check shows the actual checked report and never calls build from a dry run', async ({ page }, info) => {
  let checks = 0;
  const writes: string[] = [];
  const pageErrors: string[] = [];
  page.on('pageerror', error => pageErrors.push(error.message));
  await installDesignReads(page, 'test-workspace');
  await page.route('**/v1/**', route => route.fulfill({
    json: { brain_agent_id: 'test-brain', pending: [], workspaces: [] },
  }));
  await page.route('**/api/workspaces/**', route => {
    const request = route.request();
    const path = new URL(request.url()).pathname;
    if (request.method() !== 'GET') writes.push(path);
    if (path.endsWith('/events')) return route.fulfill({ contentType: 'text/event-stream', body: '' });
    if (path.endsWith('/mode')) return route.fulfill({ json: {
      session_id: 'brain:test-workspace', selected_mode: 'work', updated_at: null,
    } });
    if (!path.endsWith('/composition')) return route.fallback(); // Design reads the check does not count.
    checks += 1;
    return route.fulfill({ json: {
      source_hash: 'sha256:' + '2'.repeat(64), spec_hash: '1'.repeat(64), spec_ref: null, registered: false,
      mapping: { entries: [] }, models: { main: { model: 'anthropic:claude-sonnet-5-5', max_output_tokens: 4000 } },
      knowledge_indexes: ['manuals'], connectors: ['crm'], credential_refs: ['CRM_KEY'], skills: [],
      report: { ok: true, refusals: [], validation: { environment: 'dev', profile: 'assist', refusals: [], warnings: [] },
        composition: { profile: 'assist', capabilities: [], tools: [], approvals: [], limits: { model_requests: 50 },
          spend: { mode: 'brake', currency: 'USD', per_run: '5.000000' }, unverified: [] } },
    } });
  });
  await page.goto('/e2e/markdown.html?path=/workspaces/test-workspace/composition');
  await expect(page.getByRole('heading', { name: 'Composition check' })).toBeVisible();
  await expect(page.getByText('Checked only · not built', { exact: true })).toBeVisible();
  await expect(page.getByText('manuals', { exact: true })).toBeVisible();
  await expect(page.getByText('CRM_KEY', { exact: true })).toBeVisible();
  await expect(page.getByText('Claude Sonnet 5.5', { exact: true })).toBeVisible();   // in words, never the raw id
  await page.getByRole('button', { name: 'Check saved design' }).click();
  await expect.poll(() => checks).toBe(2);
  expect(writes).toEqual([]);
  expect(pageErrors).toEqual([]);
  await expect(page.getByText('1'.repeat(64), { exact: false })).toHaveCount(0);
  await page.screenshot({ path: info.outputPath('composition-report.png'), fullPage: true });
});
