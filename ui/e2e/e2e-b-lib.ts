import type { Locator, Page } from '@playwright/test';
import { mkdirSync } from 'node:fs';
import { join } from 'node:path';

/** Screenshots for the evidence folder. SHOT_DIR is set by the runner (before/ or after/); without it nothing is written. */
export async function shot(page: Page, name: string): Promise<void> {
  const dir = process.env.SHOT_DIR;
  if (!dir) return;
  mkdirSync(dir, { recursive: true });
  await page.screenshot({ path: join(dir, `${name}.png`) });
}

/** One element's screenshot (a card below the fold), same folder rules as `shot`. */
export async function shotOf(locator: Locator, name: string): Promise<void> {
  const dir = process.env.SHOT_DIR;
  if (!dir) return;
  mkdirSync(dir, { recursive: true });
  await locator.screenshot({ path: join(dir, `${name}.png`) });
}

/** The Persian setting, kept the way the Account menu keeps it. */
export async function persian(page: Page): Promise<void> {
  await page.addInitScript(() => { localStorage.setItem('agentogami_studio_language', 'fa'); });
}

export const PHONE = { width: 390, height: 844 };

// ---- a mocked host for the run-chrome fixtures (M1-M5) ---------------------------------------------------------------
import { expect } from '@playwright/test';
import { createServer, type ServerResponse } from 'node:http';
import { extraWorkspaceJson, isPageChoice, NO_SITE_MAP } from './api-fixtures';
import { nextOf } from './next-fixture';

export const WS = 'ws_123456789abc';
export const usage = { settled: { amount: 80, currency: 'USD' }, held: { amount: 0, currency: 'USD' } };
export const runResult = (over: Record<string, unknown> = {}) => ({ run_id: 'run-1', status: 'running', output: null, partial: null,
  limit_reason: null, verification_status: 'not_requested', pending_approvals: [], unresolved_operations: [], usage, ...over });
export const approvalRow = (over: Record<string, unknown> = {}) => ({ approval_id: 'ap-1', op_id: 'op-1', digest: 'd', tool_version: '1',
  requested_by: 'u1', reviewers: { roles: [], count: 1 }, decided_by: null, policy_revision: 1,
  expires_at: new Date(Date.now() + 3_600_000).toISOString(), revision: 1, status: 'pending', run_id: 'run-1', tool: 'create_task',
  description: '', args: {}, resource_key: null, allow_for_session: false, ...over });

/** Real browser EventSource and real SSE bytes from a loopback server (the pattern of native-console.spec.ts). */
export async function sseStream(page: Page) {
  const connections: { url: URL; response: ServerResponse }[] = [];
  const server = createServer((request, response) => {
    response.writeHead(200, { 'content-type': 'text/event-stream', 'cache-control': 'no-cache', 'access-control-allow-origin': '*' });
    response.write(': open\n\n');
    connections.push({ url: new URL(request.url!, 'http://fixture'), response });
  });
  await new Promise<void>(resolve => server.listen(0, '127.0.0.1', resolve));
  const address = server.address() as { port: number };
  await page.route('**/api/runs/*/events?*', route => {
    const original = new URL(route.request().url());
    return route.continue({ url: `http://127.0.0.1:${address.port}${original.pathname}${original.search}` });
  });
  return {
    connections,
    async connected(count: number) { await expect.poll(() => connections.length).toBeGreaterThanOrEqual(count); },
    emit(type: string, data: unknown, seq?: number, at = Date.now()) {
      const runId = connections.at(-1)!.url.pathname.split('/')[3];
      const body = seq === undefined ? data : { schema_version: 1, event_id: `event-${seq}`, seq, ts: new Date(at).toISOString(), type, run_id: runId, payload: data };
      connections.at(-1)!.response.write(`${seq === undefined ? '' : `id: ${seq}\n`}event: ${type}\ndata: ${JSON.stringify(body)}\n\n`);
    },
    async close() { for (const item of connections) item.response.destroy(); await new Promise<void>(resolve => server.close(() => resolve())); },
  };
}

export type Host = Awaited<ReturnType<typeof mockHost>>;
type HostOptions = { agents?: unknown[]; review?: unknown; spec?: unknown; blueprint?: unknown; operator?: boolean; quality?: unknown;
  sampleWorld?: unknown; transcript?: unknown; proposal?: { status: number; json: unknown }; diffs?: Record<string, unknown>;
  /** `GET /api/providers` (hosts/provider_api.py); without it the host answers `{}`, as a host without the route reads. */
  providers?: Record<string, unknown> };

/** One mocked host for the Agent page: the run result and the approvals are plain fields the test changes while it runs. */
export async function mockHost(page: Page, options: HostOptions = {}) {
  const state = { run: runResult() as Record<string, unknown>, approvals: [] as unknown[], posts: [] as { path: string; body: unknown }[],
    resumes: 0, tenantCalls: 0, holdTranscript: null as Promise<void> | null, created: 0, started: null as string | null, transcript: options.transcript ?? { session_id: `brain:${WS}`, latest_run_id: null, messages: [] } as unknown };
  await page.addInitScript(() => { try { localStorage.setItem('agentogami_token', 'e2e-b-token'); } catch { /* optional */ } });
  await page.route('**/v1/**', route => route.fulfill({ json: { pending: [], agents: [], workspaces: [], messages: [], choices: [] } }));
  await page.route(url => url.pathname.startsWith('/api/'), async route => {
    const request = route.request();
    const path = new URL(request.url()).pathname;
    const method = request.method();
    if (path.endsWith('/events')) return /^\/api\/runs\//.test(path) ? route.abort() : route.abort();   // a stream (sseStream, registered later, answers first) or none
    if (path === '/api/admin/tenants') { state.tenantCalls++; return options.operator ? route.fulfill({ json: { approvals: [], runs: [], operations: [], budgets: [], pending_approvals: 0, expired_pending_approvals: 0 } })
      : route.fulfill({ status: 404, json: { error: 'not found' } }); }
    if (path === '/api/inbox') return route.fulfill({ json: { count: 0, approvals: [], questions: [] } });
    if (path === '/api/providers' && options.providers) return route.fulfill({ json: options.providers });
    if (path === '/api/home/transcript') return route.fulfill({ json: { session_id: 'home:fixture', latest_run_id: null, messages: [] } });
    if (path === '/api/home') return route.fulfill({ json: { agents: options.agents ?? [{ workspace_id: WS, name: 'Blue Door FAQ', status: 'draft', version: null, spend: null }] } });
    if (path === '/api/workspaces' && method === 'POST') { state.created++; return route.fulfill({ json: { workspace_id: WS } }); }
    if (path === '/api/workspaces') return route.fulfill({ json: { workspaces: [{ workspace_id: WS, client_agent_id: 'agent-1' }] } });
    if (path === '/api/feedback/settings') return route.fulfill({ json: { deployment: true, effective: true } });
    if (path === '/api/approvals' && method === 'GET') return route.fulfill({ json: state.approvals });
    if (/^\/api\/approvals\/[^/]+$/.test(path) && method === 'POST') { state.posts.push({ path, body: request.postDataJSON() }); return route.fulfill({ json: { approval_id: path.split('/').at(-1), revision: 2, status: 'approved' } }); }
    if (/^\/api\/runs\/[^/]+\/resume$/.test(path)) { state.resumes++; state.run = { ...state.run, status: 'completed', output: 'Resumed and finished.' }; return route.fulfill({ status: 202, json: { run_id: state.run.run_id } }); }
    if (/^\/api\/runs\/[^/]+\/cancel$/.test(path)) return route.fulfill({ status: 202, json: {} });
    if (/^\/api\/sessions\/.+\/runs$/.test(path) && method === 'POST') {
      state.posts.push({ path, body: request.postDataJSON() });
      state.run = runResult({ run_id: 'run-2', status: 'running' }); state.started = 'run-2';
      return route.fulfill({ status: 202, json: { run_id: 'run-2' } });
    }
    if (/^\/api\/workspaces\/[^/]+\/agent\/runs$/.test(path) && method === 'POST') {
      state.posts.push({ path, body: request.postDataJSON() });
      state.run = runResult({ run_id: 'run-2', status: 'running' });
      return route.fulfill({ status: 202, json: { run_id: 'run-2' } });
    }
    if (/\/(brain|agent)\/runs\/[^/]+$/.test(path)) return route.fulfill({ json: { ...state.run, run_id: path.split('/').at(-1) } });
    if (path.startsWith('/api/runs/')) return route.fulfill({ json: state.run });
    if (!path.startsWith('/api/workspaces/')) return route.fulfill({ json: {} });
    if (path.endsWith('/brain/transcript') && state.holdTranscript) await state.holdTranscript;
    if (isPageChoice(path)) return route.fulfill(NO_SITE_MAP);
    const extra = extraWorkspaceJson(path, WS);
    if (path.endsWith('/blueprint') && options.blueprint) return route.fulfill({ json: options.blueprint });
    if (path.endsWith(`/${WS}/next`)) {   // the strip's one read, from the same mocked reads (the latest run: one started here, else the transcript's)
      const latest = state.started ?? (state.transcript as { latest_run_id?: string | null }).latest_run_id ?? null;
      return route.fulfill({ json: nextOf(WS, { review: options.review ?? extraWorkspaceJson('/designer/review', WS), read: null,
        version: (options.spec as { version?: number | null } | undefined)?.version ?? null, run: latest ? { ...state.run, run_id: latest } : null, approvals: state.approvals }) });
    }
    if (path.endsWith('/designer/review') && options.review) return route.fulfill({ json: options.review });
    if (path.endsWith('/spec/current') && options.spec) return route.fulfill({ json: options.spec });
    if (path.endsWith('/quality') && options.quality) return route.fulfill({ json: options.quality });
    if (path.endsWith('/sample-world') && options.sampleWorld) return route.fulfill({ json: options.sampleWorld });
    if (path.endsWith('/spec-diffs') && options.diffs) return route.fulfill({ json: { diffs: Object.keys(options.diffs) } });
    if (/\/spec-diffs\/[^/]+$/.test(path) && options.diffs) return route.fulfill({ json: options.diffs[path.split('/').at(-1)!] });
    if (path.endsWith('/files/design/proposed-spec.json')) return route.fulfill({ status: options.proposal?.status ?? 404, json: options.proposal?.json ?? { error: 'No saved proposal' } });
    if (path.endsWith('/quality/starters')) return route.fulfill({ json: { questions: [] } });
    if (path.endsWith('/improvement') || path.includes('/improvement/')) return route.fulfill({ json: path.endsWith('/alerts') ? [] : { improve: { action: 'nothing', reason: 'x' },
      new_set_version: { action: 'nothing', reason: 'x' }, weekly: { action: 'nothing', reason: 'x' }, weekly_scheduled: false, baseline_evaluation_id: null, candidates: [] } });
    if (extra !== undefined) return route.fulfill({ json: extra });
    return route.fulfill({ json: path.endsWith('/brain/transcript') ? state.transcript
      : path.endsWith('/spec/current') ? { version: null, resolved: null }
      : path.endsWith('/composition') ? { report: { ok: false, refusals: [], composition: null, validation: null } }
      : path.endsWith('/mode') ? { session_id: `brain:${WS}`, selected_mode: 'chat', updated_at: null }
      : path.endsWith('/status') ? { workspace_id: WS, client_agent_id: 'agent-1', name: 'Blue Door FAQ' }
      : { workspace_id: WS } });
  });
  return state;
}
