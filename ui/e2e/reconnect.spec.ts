import { expect, test } from '@playwright/test';
import { createServer, type ServerResponse } from 'node:http';
import { viewAs } from './view-as';

// Quick win 4 (UI review 2026-11-29): the Chat | Work switch is an Advanced-view control, so these journeys start in Advanced.
test.beforeEach(async ({ page }) => { await viewAs(page, 'advanced'); });

const workspace = 'ws_123456789abc';
const result = { run_id: 'active', status: 'running', output: null, partial: null,
  limit_reason: null, verification_status: 'not_requested', pending_approvals: [], unresolved_operations: [],
  usage: { settled: { amount: 0, currency: 'USD' }, held: { amount: 0, currency: 'USD' } } };

for (const designer of [false, true]) test(`T05.35 ${designer ? 'designer' : 'agent'} reconnect restores the mode and the stopping state`, async ({ page }) => {
  let cancelled = false;
  let terminal = false;
  let releaseRead: (() => void) | undefined;
  const writes: string[] = [];
  const connections: { after: number; response: ServerResponse }[] = [];
  const emit = (response: ServerResponse, type: string, seq: number) => response.write(
    `id: ${seq}\nevent: ${type}\ndata: ${JSON.stringify({ run_id: 'active', type, seq, payload: {} })}\n\n`);
  const server = createServer((request, response) => {
    const after = Number(new URL(request.url!, 'http://test').searchParams.get('after_seq'));
    connections.push({ after, response });
    response.writeHead(200, { 'content-type': 'text/event-stream', 'access-control-allow-origin': 'http://127.0.0.1:5197' });
    response.write(': open\n\n');
    if (cancelled && after < 3) emit(response, 'run.cancel_requested', 3);
  });
  await new Promise<void>(resolve => server.listen(0, '127.0.0.1', resolve));
  await page.route('**/v1/**', route => route.fulfill({ json: { pending: [], agents: [], workspaces: [], choices: [] } }));
  await page.route(/\/api\//, async route => {
    const request = route.request();
    const url = new URL(request.url());
    const path = url.pathname;
    if (!path.startsWith('/api/')) return route.fallback();
    if (request.method() !== 'GET') {
      writes.push(`${request.method()} ${path}`);
      if (path.endsWith('/cancel')) { cancelled = true; emit(connections.at(-1)!.response, 'run.cancel_requested', 3); }
      return route.fulfill({ status: 202, json: {} });
    }
    if (path.endsWith('/events')) return route.continue({ url: `http://127.0.0.1:${(server.address() as {port: number}).port}/${url.search}` });
    if (/\/(brain|agent)\/runs\/active$/.test(path)) {
      if (terminal) await new Promise<void>(resolve => { releaseRead = resolve; });
      return route.fulfill({ json: { ...result, status: terminal ? 'cancelled' : 'running' } });
    }
    return route.fulfill({ json: path.endsWith('/brain/transcript') ? { session_id: `brain:${workspace}`, latest_run_id: 'active', messages: [] }
      : path.endsWith('/mode') ? { session_id: `brain:${workspace}`, selected_mode: 'work', updated_at: null }
      : path.endsWith('/status') ? { workspace_id: workspace, client_agent_id: 'agent' }
      : path.endsWith('/composition') ? { report: { ok: false, refusals: [], composition: null, validation: null } }
      : path.endsWith('/spec/current') ? { version: null, resolved: null }
      : path === '/api/home' ? { agents: [] } : path === '/api/inbox' ? { count: 0, approvals: [], questions: [] } : {} });
  });
  try {
    await page.goto(`/workspaces/${workspace}/agent/${designer ? 'design?brain_run' : 'try?try_run'}=active`);
    await expect.poll(() => connections.length).toBeGreaterThan(0);
    await page.getByRole('button', { name: 'Stop', exact: true }).click();
    await expect(page.getByRole('button', { name: 'Stopping', exact: true })).toBeDisabled();
    const beforeReload = connections.length;
    await page.reload();
    await expect.poll(() => connections.length).toBeGreaterThan(beforeReload);
    expect(connections.at(-1)!.after).toBe(0); // run identity persists, durable cursor reconstructs from zero
    await expect(page.getByRole('button', { name: 'Stopping', exact: true })).toBeDisabled();
    if (designer) await expect(page.getByRole('button', { name: 'Work', exact: true })).toHaveAttribute('aria-pressed', 'true');
    const beforeReconnect = connections.length;
    connections.at(-1)!.response.destroy();
    await expect.poll(() => connections.length).toBe(beforeReconnect + 1);
    expect(connections.at(-1)!.after).toBe(3);
    await expect(page.getByRole('button', { name: 'Stopping', exact: true })).toBeDisabled();
    expect(writes).toEqual(['POST /api/runs/active/cancel']);
    terminal = true;
    emit(connections.at(-1)!.response, 'run.cancelled', 4);
    await expect.poll(() => Boolean(releaseRead)).toBe(true);
    await expect(page.getByText('Stopped by you', { exact: true })).toHaveCount(0);
    await expect(page.getByRole('button', { name: 'Stopping', exact: true })).toBeDisabled();
    releaseRead!();
    await expect(page.getByText('Stopped by you', { exact: true })).toBeVisible();
    await expect(page.getByRole('button', { name: 'Stopping', exact: true })).toHaveCount(0);
    expect(writes).toEqual(['POST /api/runs/active/cancel']);
  } finally {
    releaseRead?.();
    for (const connection of connections) connection.response.destroy();
    server.closeAllConnections();
    await new Promise<void>(resolve => server.close(() => resolve()));
  }
});

for (const designer of [false, true]) for (const status of ['waiting_approval', 'needs_reconciliation']) test(
  `T05.35 ${designer ? 'designer' : 'agent'} reload restores canonical ${status} without consuming it`, async ({ page }, info) => {
    const writes: string[] = [];
    const approval = { approval_id: 'pending', op_id: 'operation', digest: '1'.repeat(64), tool_version: '1',
      requested_by: 'requester', reviewers: { roles: ['client'], count: 1 }, decided_by: null,
      policy_revision: 2, expires_at: new Date(Date.now() + 60_000).toISOString(), revision: 3, status: 'pending',
      run_id: 'active', tool: 'brain.build_agent', description: 'Build your agent', args: {}, resource_key: 'resource', allow_for_session: false };
    //  (ffb383fc2): a needs_reconciliation turn reads the run's unknown writes from GET /api/runs/{id}/unknown.
    const unknown = [{ op_id: 'operation', run_id: 'active', tool: 'send_email', description: 'Send the weekly report',
      destination: 'email', digest: '2'.repeat(64), status: 'unknown', resolution: null }];
    await page.route('**/v1/**', route => route.fulfill({ json: { pending: [], agents: [], workspaces: [], choices: [] } }));
    await page.route(/\/api\//, route => {
      const request = route.request();
      const path = new URL(request.url()).pathname;
      if (!path.startsWith('/api/')) return route.fallback();
      if (request.method() !== 'GET') writes.push(`${request.method()} ${path}`);
      if (path.endsWith('/events')) return route.abort();
      return route.fulfill({ json: /\/(brain|agent)\/runs\/active$/.test(path) ? { ...result, status,
        pending_approvals: status === 'waiting_approval' ? ['pending'] : [],
        unresolved_operations: status === 'needs_reconciliation' ? ['operation'] : [] }
        : path === '/api/approvals' ? [approval]
        : path === '/api/runs/active/unknown' ? (status === 'needs_reconciliation' ? unknown : [])
        : path.endsWith('/brain/transcript') ? { session_id: `brain:${workspace}`, latest_run_id: 'active', messages: [] }
        : path.endsWith('/mode') ? { session_id: `brain:${workspace}`, selected_mode: 'work', updated_at: null }
        : path.endsWith('/status') ? { workspace_id: workspace, client_agent_id: 'agent' }
        : path.endsWith('/composition') ? { report: { ok: false, refusals: [], composition: null, validation: null } }
        : path.endsWith('/spec/current') ? { version: null, resolved: null }
        : path === '/api/home' ? { agents: [] } : path === '/api/inbox' ? { count: 0, approvals: [], questions: [] } : {} });
    });
    await page.goto(`/workspaces/${workspace}/agent/${designer ? 'design?brain_run' : 'try?try_run'}=active`);
    await expect(page.getByRole('button', { name: 'Stop', exact: true })).toBeEnabled();
    await page.reload();
    await expect(page.getByRole('button', { name: 'Stop', exact: true })).toBeEnabled();
    if (designer) await expect(page.getByRole('button', { name: 'Work', exact: true })).toHaveAttribute('aria-pressed', 'true');
    if (status === 'waiting_approval') {
      await expect(page.getByLabel('Run activity')).toContainText('Waiting for approval');
      await expect(page.getByRole('button', { name: 'Approve and build', exact: true })).toBeVisible();
    } else {
      await expect(page.getByText("Needs review: an action's outcome is unknown", { exact: true })).toBeVisible();
      const card = page.getByRole('group', { name: "An action's outcome is unknown" });
      await expect(card).toContainText('Send the weekly report');
      await expect(card.getByRole('button', { name: 'It did not happen' })).toBeEnabled();
      if (designer) await page.screenshot({ path: info.outputPath('needs-review.png'), fullPage: true });
    }
    await expect(page.getByText('Saved', { exact: true })).toHaveCount(0);
    expect(writes).toEqual([]);
  });
