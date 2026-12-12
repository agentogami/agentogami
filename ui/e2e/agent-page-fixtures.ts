import type { Page } from '@playwright/test';
import { extraWorkspaceJson, isPageChoice, NO_SITE_MAP } from './api-fixtures';
import { nextOf } from './next-fixture';

/** The mock host the Agent page track's specs and screenshots share: each read the page makes is answered; nothing writes. */
export const wid = 'ws_123456789abc';
export const HASH = 'a1b2c3d4e5f60718293a4b5c6d7e8f90a1b2c3d4e5f60718293a4b5c6d7e8f90';
export const spec = { client_id: 'c1', name: 'orders', version: HASH, spec_hash: HASH };
export const phase = (name: string, label: string, status: string, reasons: string[] = []) => ({ phase: name, label, status, reasons });
export const gates = (over: Record<string, unknown> = {}) => ({ evaluation_id: 'e1', report_sha256: 'x', phase: 'completed', gates: { complete: true, safety: true, easy: true, overall: true, regressions: true },
  failing: [], eligible: true, accepted_exceptions: [], passed: 18, of: 20, ...over });
export const review = (over: Record<string, unknown> = {}) => ({ workspace_id: wid, current_phase: null, sources: [], spec, draft: null,
  phases: [phase('understand', 'Understand', 'passed'), phase('learn', 'Learn', 'passed'), phase('design', 'Design', 'passed'), phase('build', 'Build', 'passed'),
    phase('self_test', 'Self-test', 'passed'), phase('review', 'Review', 'open'), phase('deliver', 'Go live', 'blocked')],
  gates: gates(), approval: { approved: false, rejected: false, event_id: null }, deliver: { clicked: false, event_id: null, available: false, reasons: ['Approve this exact specification first'] },
  can_approve: true, can_accept_risk: [], blockers: [],
  evidence: [{ setting: 'purpose', value: 'Answer questions about orders', kind: 'client_words', evidence: 'Help customers with orders' }], ...over });
export const KEY = 'gl0123456789abcdef012345';
export const live = (over: Record<string, unknown> = {}) => ({ configured: true, status: 'not_live', step: null, reason: null, deployer_running: true, version: null, current: true,
  audience: 'customer', chat_url: null, api_url: null, public_key: null, snippet: null, allowed_origins: [], signed_identity: false, identity_secret_file: null,
  staff_token_file: null, local: false, knowledge_chunks: null, can_stop: false, can_start: false, ...over });
export const liveNow = (over: Record<string, unknown> = {}) => live({ status: 'live', version: { name: 'orders', version: 'v2', spec_hash: HASH }, chat_url: 'http://127.0.0.1:18470/chat',
  api_url: 'http://127.0.0.1:18470', public_key: KEY, can_stop: true, ...over });

type Mock = { review?: unknown; live?: unknown; current?: unknown; history?: unknown; knowledge?: unknown; run?: Record<string, unknown> };
export async function host(page: Page, mock: Mock = {}) {
  const posts: string[] = [];
  page.on('request', request => { if (request.method() !== 'GET') posts.push(new URL(request.url()).pathname); });
  await page.route('**/api/home', route => route.fulfill({ json: { agents: [{ workspace_id: wid, name: 'Returns helper', status: 'draft', version: null, spend: null }] } }));
  await page.route('**/api/workspaces', route => route.fulfill({ json: { workspaces: [{ workspace_id: wid, client_agent_id: 'agent-old' }] } }));
  await page.route('**/api/inbox', route => route.fulfill({ json: { count: 0, approvals: [], questions: [] } }));
  await page.route(url => url.pathname === '/api/feedback/settings', route => route.fulfill({ json: { deployment: true, effective: true } }));
  await page.route('**/api/workspaces/*/**', route => {
    const path = new URL(route.request().url()).pathname;
    if (isPageChoice(path)) return route.fulfill(NO_SITE_MAP);
    const extra = extraWorkspaceJson(path, wid);
    if (path.endsWith(`/${wid}/next`)) return route.fulfill({ json: nextOf(wid, { review: mock.review ?? extraWorkspaceJson('/designer/review', wid), live: mock.live,
      version: (mock.current as { version?: number | null } | undefined)?.version ?? null, run: mock.run ?? null,
      read: Array.isArray((mock.knowledge as { sources?: unknown[] } | undefined)?.sources) ? (mock.knowledge as { sources: unknown[] }).sources.length : null }) });
    if (path.endsWith('/designer/review') && mock.review !== undefined) return route.fulfill({ json: mock.review });
    if (path.endsWith('/designer/knowledge') && mock.knowledge !== undefined) return route.fulfill({ json: mock.knowledge });
    if (path.endsWith('/designer/live') && mock.live !== undefined) return route.fulfill({ json: mock.live });
    if (path.endsWith('/spec/current') && mock.current !== undefined) return route.fulfill({ json: mock.current });
    if (path.endsWith('/improvement/history') && mock.history !== undefined) return route.fulfill({ json: mock.history });
    if (extra !== undefined) return route.fulfill({ json: extra });
    return route.fulfill({ json: path.endsWith('/brain/transcript') ? { session_id: `brain:${wid}`, latest_run_id: null, messages: [] }
      : path.endsWith('/mode') ? { session_id: `brain:${wid}`, selected_mode: 'chat', updated_at: null }
      : path.endsWith('/composition') ? { report: { ok: false, refusals: [], composition: null, validation: null } }
      : path.endsWith('/files/design/proposed-spec.json') ? { content: '' }
      : path.endsWith('/quality') ? { report: null, coverage: { untested_tiles: [], untested_evidence_settings: null } }
      : path.endsWith('/quality/starters') ? { questions: [] }
      : path.endsWith('/conversations') ? { items: [], next_cursor: null, live: { state: 'unavailable', reason: 'not_live', message: 'This agent is not live.' }, test: { state: 'ok' } }
      : { workspace_id: wid, client_agent_id: null, tools: [], secrets: [], diffs: [], feedback: [], golden_set: null, reports: [] } });
  });
  await page.route('**/v1/**', route => route.fulfill({ json: { tools: [], secrets: [], diffs: [], choices: [], content: '', pending: [], agents: [], workspaces: [] } }));
  return posts;
}

