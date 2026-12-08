import { test, expect } from '@playwright/test';

test('T05.20 Studio requests tests, waits for native approval, and reads the verified report', async ({ page }) => {
  let approved = false;
  const starts: unknown[] = [];
  const forbidden: string[] = [];
  const root = '/api/workspaces/ws_111111111111/tools';
  const manifest = { name: 'example', version: 1, purpose: 'Double values', side_effects: false,
    secret_refs: [], egress: [], dependencies: [], reads: [], writes: [], traces_to: [] };
  await page.route('**/v1/**', route => {
    forbidden.push(new URL(route.request().url()).pathname);
    return route.fulfill({ json: { tools: [{ name: 'example', version: 1, manifest,
      approval_hash: 'sha256:a', code: '', tests: '', tests_passed: false, approved: false, registered: false }] } });
  });
  await page.route(/\/api\/(workspaces|runs|approvals)(\/|\?)/, route => {
    const request = route.request();
    const path = new URL(request.url()).pathname;
    if (path === root) return route.fulfill({ json: { tools: [{ name: 'example', version: 1, manifest,
      approval_hash: 'sha256:a', code: '', tests: '', tests_passed: approved, approved: false, registered: false,
      sandbox_report: approved ? { ok: true, stdout: 'SANDBOX_TESTS_OK', stderr: '' } : null }] } });
    if (path === root + '/execution-tasks') return route.fulfill({ json: { tasks: [{ task_id: 'private-task', objective: 'Check the reporting tool' }] } });
    if (path === root + '/example/sandbox-test') {
      starts.push(request.postDataJSON());
      return route.fulfill({ status: 202, json: { run_id: 'private-run' } });
    }
    if (path === '/api/runs/private-run') return route.fulfill({ json: { run_id: 'private-run', status: approved ? 'completed' : 'waiting_approval',
      pending_approvals: approved ? [] : ['approval-1'], unresolved_operations: [], output: null, partial: null,
      limit_reason: null, verification_status: 'not_requested', usage: {} } });
    if (path === '/api/approvals/approval-1' && request.method() === 'POST') {
      expect(request.postDataJSON()).toEqual({ decision: 'approve', revision: 1 });
      approved = true;
      return route.fulfill({ json: { approval_id: 'approval-1', revision: 2, status: 'approved' } });
    }
    if (path === '/api/approvals') return route.fulfill({ json: [{ approval_id: 'approval-1', run_id: 'private-run', op_id: 'private-op',
      digest: 'sha256:a', tool_version: '1', requested_by: 'staff', reviewers: { roles: ['client'], count: 1, not_requester: false },
      decided_by: null, policy_revision: 1, expires_at: '2099-01-01T00:00:00Z', revision: 1, status: 'pending',
      tool: 'test_scaffold', description: 'Test example version 1', args: {}, resource_key: null, allow_for_session: false }] });
    return route.fulfill({ status: 404, json: { detail: 'unknown test route' } });
  });
  await page.goto('/e2e/scaffold.html');
  await page.getByLabel('Task for scaffold tests').selectOption('private-task', { timeout: 5000 });
  await page.getByRole('button', { name: 'Run sandbox tests', exact: true }).click();
  await expect(page.getByText('Waiting for approval', { exact: true })).toBeVisible();
  await expect(page.getByText('Sandbox tests passed', { exact: true })).toHaveCount(0);
  await expect(page.getByRole('button', { name: 'Allow for this session' })).toHaveCount(0);
  await page.getByRole('button', { name: 'Allow once', exact: true }).click();
  await expect(page.getByText('Sandbox tests passed', { exact: true })).toBeVisible();
  await expect(page.getByText('Static checks passed', { exact: true })).toBeVisible(); // REVIEW.md Phase A review 4: the chip says the status in words
  expect(starts).toHaveLength(1);
  expect(starts[0]).toMatchObject({ task: 'private-task', version: 1 });
  expect(Object.keys(starts[0] as object).sort()).toEqual(['request_key', 'task', 'version']);
  expect(forbidden).toEqual([]);
  await expect(page.locator('main')).not.toContainText('private-task');
  await expect(page.locator('main')).not.toContainText('private-run');
});

test('T05.20 Studio reuses a lost-ACK request key after an earlier terminal run', async ({ page }) => {
  const starts: { request_key: string }[] = [];
  const root = '/api/workspaces/ws_111111111111/tools';
  const manifest = { name: 'example', version: 1, purpose: 'Double values', side_effects: false,
    secret_refs: [], egress: [], dependencies: [], reads: [], writes: [], traces_to: [] };
  await page.route(/\/api\/(workspaces|runs)(\/|\?)/, route => {
    const path = new URL(route.request().url()).pathname;
    if (path === root) return route.fulfill({ json: { tools: [{ name: 'example',version: 1,manifest,
      approval_hash: 'sha256:a',code: '',tests: '',tests_passed: false,approved: false,registered: false }] } });
    if (path === root + '/execution-tasks') return route.fulfill({ json: { tasks: [{ task_id: 'private-task',objective: 'Check the reporting tool' }] } });
    if (path === root + '/example/sandbox-test') {
      starts.push(route.request().postDataJSON());
      if (starts.length === 2) return route.abort('failed');
      return route.fulfill({ status: 202,json: { run_id: starts.length === 1 ? 'failed-run' : 'retried-run' } });
    }
    if (path.startsWith('/api/runs/')) return route.fulfill({ json: { run_id: path.split('/').at(-1),status: 'failed',
      pending_approvals: [],unresolved_operations: [],output: null,partial: null,limit_reason: null,verification_status: 'not_requested',usage: {} } });
    return route.fulfill({ status: 404,json: { detail: 'unknown test route' } });
  });
  await page.goto('/e2e/scaffold.html');
  await page.getByLabel('Task for scaffold tests').selectOption('private-task');
  await page.getByRole('button',{ name: 'Run sandbox tests',exact: true }).click();
  await expect(page.getByRole('status')).toHaveText('Failed');
  await page.getByRole('button',{ name: 'Run sandbox tests',exact: true }).click();
  await expect(page.getByText('Scaffold tests unavailable',{ exact: true })).toBeVisible();
  const retried = page.waitForResponse(response => response.url().endsWith('/example/sandbox-test') && response.status() === 202);
  await page.getByRole('button',{ name: 'Run sandbox tests',exact: true }).click();
  await retried;
  expect(starts).toHaveLength(3);
  expect(starts[1].request_key).not.toBe(starts[0].request_key);
  expect(starts[2].request_key).toBe(starts[1].request_key);
});

test('T05.10 the Tools tab sends a tool that passed its tests to the Inbox and calls no retired route', async ({ page }) => {
  const calls: string[] = [];
  const manifest = { name: 'example', version: 1, purpose: 'Double values', side_effects: false,
    secret_refs: [], egress: [], dependencies: [], reads: [], writes: [], traces_to: [] };
  await page.route(/^https?:\/\/[^/]+\/(api|v1)\//, route => {
    const request = route.request();
    const path = new URL(request.url()).pathname;
    calls.push(`${request.method()} ${path}`);
    if (path === '/api/workspaces/ws_111111111111/tools') return route.fulfill({ json: { tools: [{ name: 'example', version: 1,
      manifest, approval_hash: 'sha256:a', code: '', tests: '', tests_passed: true, approved: false, registered: false,
      sandbox_report: { ok: true, stdout: 'SANDBOX_TESTS_OK', stderr: '' } }] } });
    if (path.endsWith('/execution-tasks')) return route.fulfill({ json: { tasks: [] } });
    return route.fulfill({ status: 404, json: { detail: 'unknown test route' } });
  });
  await page.goto('/e2e/scaffold.html');
  await expect(page.getByText('Proposed tool: example')).toBeVisible();
  await expect(page.getByRole('button', { name: 'Approve this capability' })).toHaveCount(0);
  const link = page.getByRole('link', { name: 'Open your Inbox' });
  await expect(link).toHaveAttribute('href', '/inbox');
  expect(calls.filter(call => !call.startsWith('GET /api/workspaces/ws_111111111111/tools'))).toEqual([]);
  expect(calls.some(call => call.includes('/v1/') || call.includes('/confirmations'))).toBe(false);
});

test('T05.10 a tool whose tests have not passed shows no Inbox pointer yet', async ({ page }) => {
  const manifest = { name: 'example', version: 1, purpose: 'Double values', side_effects: false,
    secret_refs: [], egress: [], dependencies: [], reads: [], writes: [], traces_to: [] };
  await page.route(/^https?:\/\/[^/]+\/api\//, route => {
    const path = new URL(route.request().url()).pathname;
    if (path === '/api/workspaces/ws_111111111111/tools') return route.fulfill({ json: { tools: [{ name: 'example', version: 1,
      manifest, approval_hash: 'sha256:a', code: '', tests: '', tests_passed: false, approved: false, registered: false }] } });
    return route.fulfill({ json: { tasks: [] } });
  });
  await page.goto('/e2e/scaffold.html');
  await expect(page.getByText('Sandbox tests must pass first', { exact: false })).toBeVisible();
  await expect(page.getByRole('link', { name: 'Open your Inbox' })).toHaveCount(0);
});
