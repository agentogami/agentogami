import type { Page } from '@playwright/test';
import { extraWorkspaceJson } from './api-fixtures';
import { choiceOf } from './page-choice-fixtures';
import { nextOf } from './next-fixture';

/** The Studio redesign's mock host (plan 2026-11-29, slices 1 to 4): one agent walked through every state a non-expert meets, from the
 * designer's first turn to a switched version. The host is answered at the network edge; `state.step` picks what every read answers, and
 * the decision routes answer what the real host would (an approval makes Go live available, a deliver click starts the live agent).
 * Every POST is recorded with its body so a spec can assert what was decided, by which click, bound to which hash. */
export const WS = 'ws_123456789abc';
export const HASH = 'a1b2c3d4e5f60718293a4b5c6d7e8f90a1b2c3d4e5f60718293a4b5c6d7e8f90';
export const HASH_NEXT = 'f0e1d2c3b4a5968778695a4b3c2d1e0ff0e1d2c3b4a5968778695a4b3c2d1e0f';

export const STEPS = ['working', 'quiet', 'pages', 'key', 'build', 'testing', 'built', 'try', 'going-live', 'live', 'new-version', 'trouble'] as const;
export type Step = (typeof STEPS)[number];

const usage = { settled: { amount: 80, currency: 'USD' }, held: { amount: 0, currency: 'USD' } };
export const runResult = (over: Record<string, unknown> = {}) => ({ run_id: 'run-1', status: 'completed', output: 'Done.', partial: null,
  limit_reason: null, verification_status: 'not_requested', pending_approvals: [], unresolved_operations: [], usage, ...over });
const choice = (value: string, allowed: string[]) => ({ value, allowed, default: true, revision: 0 });
export const BUILD_ROW = { approval_id: 'ap-1', op_id: 'op-1', digest: 'd', tool_version: '1', requested_by: 'u1', reviewers: { roles: [], count: 1 },
  decided_by: null, policy_revision: 1, expires_at: new Date(Date.now() + 3_600_000).toISOString(), revision: 1, status: 'pending', run_id: 'run-1',
  tool: 'brain.build_agent', resource_key: null, allow_for_session: false, args: {},
  description: JSON.stringify({ workspace_id: WS, card: { purpose: 'Answer return questions from the shop website and the return policy.',
    audience: choice('customer', ['customer', 'internal']), profile: choice('assist', ['assist', 'act']), knowledge_sources: ['Return policy page'],
    connections: ['Shop'], self_test_cap: { amount: 2_000_000, currency: 'USD', display: 'USD 2.00' }, assumed: [] },
    metadata: { profile: 'assist', audience: 'customer', model: 'anthropic:claude-sonnet-4-6' } }) };

const phase = (name: string, label: string, status: string, reasons: string[] = []) => ({ phase: name, label, status, reasons });
const spec = (hash = HASH) => ({ client_id: 'c1', name: 'Returns helper', version: hash, spec_hash: hash });
const empty = extraWorkspaceJson('/designer/review', WS) as Record<string, unknown>;

/** The review card of a built version: approved or not, delivered or not, with its final test as a report beside Go live. */
function builtReview(over: { approved?: boolean; clicked?: boolean; liveNow?: boolean; test?: Record<string, unknown>; selfTest?: unknown; hash?: string; improved?: boolean } = {}) {
  const approved = over.approved ?? true;
  return { workspace_id: WS, current_phase: approved ? 'deliver' : 'review', sources: [], spec: spec(over.hash), draft: null,
    phases: [phase('understand', 'Understand', 'passed'), phase('design', 'Design', 'passed'), phase('build', 'Build', 'passed'),
      phase('self_test', 'Self-test', over.test?.state === 'running' ? 'open' : 'passed'), phase('review', 'Review', approved ? 'passed' : 'open'),
      phase('deliver', 'Go live', over.liveNow ? 'passed' : approved ? 'open' : 'blocked')],
    gates: over.test?.state === 'running' ? null : { evaluation_id: 'e1', report_sha256: 'r'.repeat(64), phase: 'completed', gates: {}, failing: [], eligible: true,
      accepted_exceptions: [], passed: 18, of: 20 },
    approval: { approved, rejected: false, event_id: approved ? 'ev-approve' : null },
    deliver: { clicked: over.clicked ?? false, event_id: over.clicked ? 'ev-deliver' : null, available: approved && !over.clicked,
      reasons: approved ? [] : ['Approve this exact specification first'] },
    can_approve: !approved, can_accept_risk: [], blockers: [], evidence: [], self_test: over.selfTest ?? null,
    test: over.test ?? { state: 'passed', passed: 18, of: 20 }, improving: false };
}

export const liveView = (over: Record<string, unknown> = {}) => ({ configured: true, status: 'not_live', step: null, reason: null, deployer_running: true,
  version: null, current: true, audience: 'customer', chat_url: null, api_url: null, public_key: null, snippet: null, allowed_origins: [], signed_identity: false,
  identity_secret_file: null, staff_token_file: null, local: false, knowledge_chunks: null, can_stop: false, can_start: false, ...over });
const servingNow = (over: Record<string, unknown> = {}) => liveView({ status: 'live', version: { name: 'Returns helper', version: 'v1', spec_hash: HASH },
  chat_url: 'http://127.0.0.1:18470/chat', api_url: 'http://127.0.0.1:18470', public_key: 'gl0123456789abcdef012345', can_stop: true, ...over });

const said = (runId: string, extra: unknown[] = []) => ({ session_id: `brain:${WS}`, latest_run_id: runId, messages: [
  { role: 'user', parts: [{ kind: 'text', id: 'run-0:0:0', text: 'Help my customers with return questions from my shop website.' }] },
  { role: 'assistant', parts: [{ kind: 'text', id: 'run-0:1:0', text: 'I will look at your site and your return policy.' }] },
  ...extra] });

export type JourneyState = {
  step: Step;
  posts: { path: string; body: Record<string, unknown> }[];
  review: Record<string, unknown>;
  live: Record<string, unknown>;
  run: Record<string, unknown>;
  runId: string;
  approvals: unknown[];
  transcript: unknown;
  pageChoice: unknown;
  /** A test may hold the agent's run start open (a reload while the question is on its way). */
  holdAgentStart: Promise<void> | null;
  agentStarts: Record<string, unknown>[];
  /** What the designer's run start answers instead of 202 (a 402 or a 500), when set. */
  startReply: { status: number; json: unknown } | null;
  /** Slice 7: the person's Home conversation (the journey starts there) and the agents the person made from it. */
  home: { asked: string | null; created: number };
};

/** What every read answers at one step. A decision route moves the state on as the real host would. */
export function stateOf(step: Step): Omit<JourneyState, 'posts' | 'holdAgentStart' | 'agentStarts' | 'startReply' | 'home'> {
  const done = runResult();
  switch (step) {
    case 'working': return { step, review: empty, live: liveView({ configured: true }), runId: 'run-1', run: runResult({ status: 'running', output: null }), approvals: [],
      transcript: said('run-1', [{ role: 'user', parts: [{ kind: 'text', id: 'run-1:0:0', text: 'My site is https://shop.example.com' }] }]), pageChoice: null };
    case 'quiet': return { step, review: empty, live: liveView(), runId: 'run-0', run: done, approvals: [], transcript: said('run-0'), pageChoice: null };
    case 'pages': return { step, review: empty, live: liveView(), runId: 'run-0', run: done, approvals: [], transcript: said('run-0'),
      pageChoice: choiceOf({ run_id: 'run-0' }) };
    case 'key': return { step, review: { ...empty, sources: [{ key: 'shop-key', kind: 'connection', state: 'pending', service: 'Shop' }] }, live: liveView(),
      runId: 'run-0', run: done, approvals: [], pageChoice: null,
      transcript: said('run-0', [{ role: 'assistant', parts: [{ kind: 'credential_request', id: 'run-0:2:0',
        need: { service: 'Shop', ref: 'shop-key', kind: 'http', scope: 'Read orders' } }] }]) };
    case 'build': return { step, review: empty, live: liveView(), runId: 'run-1', run: runResult({ status: 'running', output: null, pending_approvals: ['ap-1'] }),
      approvals: [BUILD_ROW], transcript: said('run-1', [{ role: 'user', parts: [{ kind: 'text', id: 'run-1:0:0', text: 'Yes, build it.' }] }]), pageChoice: null };
    case 'testing': return { step, review: builtReview({ test: { state: 'running', passed: null, of: null }, selfTest: { done: 12, total: 40 } }), live: liveView(),
      runId: 'run-0', run: done, approvals: [], transcript: said('run-0'), pageChoice: null };
    case 'built': case 'try': return { step, review: builtReview({ approved: false }), live: liveView(), runId: 'run-0', run: done, approvals: [], transcript: said('run-0'), pageChoice: null };
    case 'going-live': return { step, review: builtReview({ clicked: true }), live: liveView({ status: 'starting', step: 'Starting the agent' }), runId: 'run-0', run: done,
      approvals: [], transcript: said('run-0'), pageChoice: null };
    case 'live': return { step, review: builtReview({ clicked: true, liveNow: true }), live: servingNow(), runId: 'run-0', run: done, approvals: [],
      transcript: said('run-0'), pageChoice: null };
    case 'new-version': return { step, review: builtReview({ hash: HASH_NEXT, improved: true }), live: servingNow({ current: false }), runId: 'run-0', run: done,
      approvals: [], transcript: said('run-0'), pageChoice: null };
    case 'trouble': return { step, review: empty, live: liveView(), runId: 'run-1', run: runResult({ status: 'failed', output: null }), approvals: [],
      transcript: said('run-1', [{ role: 'user', parts: [{ kind: 'text', id: 'run-1:0:0', text: 'Use the return policy page too.' }] }]), pageChoice: null };
  }
}

export async function journeyHost(page: Page, first: Step) {
  const state: JourneyState = { ...stateOf(first), posts: [], holdAgentStart: null, agentStarts: [], startReply: null, home: { asked: null, created: 0 } };
  await page.addInitScript(() => { try { localStorage.setItem('agentogami_token', 'journey-token'); } catch { /* optional */ } });
  await page.route('**/v1/**', route => route.fulfill({ json: { pending: [], agents: [], workspaces: [], messages: [], choices: [] } }));
  await page.route(url => url.pathname.startsWith('/api/'), async route => {
    const request = route.request();
    const path = new URL(request.url()).pathname;
    const method = request.method();
    if (method !== 'GET') state.posts.push({ path, body: (() => { try { return request.postDataJSON() ?? {}; } catch { return {}; } })() });
    if (path.endsWith('/events')) return route.abort();
    if (path === '/api/admin/tenants') return route.fulfill({ status: 404, json: { error: 'not found' } });
    if (path === '/api/inbox') return route.fulfill({ json: { count: 0, approvals: [], questions: [] } });
    if (path === '/api/live-inbox') return route.fulfill({ json: { agents: [] } });
    if (path === '/api/tasks') return route.fulfill({ json: { tasks: [], can_control: false } });
    if (path === '/api/credentials') return route.fulfill({ json: { credentials: [] } });
    // Slice 7: Home. A message there is answered by the brain with one short reply and a start_build card holding the person's words.
    if (path === '/api/home/runs' && method === 'POST') { state.home.asked = (request.postDataJSON() as { input: string }).input; return route.fulfill({ status: 202, json: { run_id: 'run-home' } }); }
    if (path === '/api/runs/run-home') return route.fulfill({ json: runResult({ run_id: 'run-home', output: 'I can build that for you.' }) });
    if (path === '/api/home/transcript') return route.fulfill({ json: state.home.asked === null ? { session_id: 'home:fixture', latest_run_id: null, messages: [] }
      : { session_id: 'home:fixture', latest_run_id: 'run-home', messages: [
        { role: 'user', parts: [{ kind: 'text', id: 'run-home:0:0', text: state.home.asked }] },
        { role: 'assistant', parts: [{ kind: 'tool', id: 'run-home:1:0', name: 'offer_actions', args: {}, state: 'completed', output: null, error: null, compacted: false },
          { kind: 'actions', id: 'run-home:1:0:actions', cards: [{ kind: 'start_build', label: 'Build my returns helper', brief: state.home.asked }] }] },
        { role: 'assistant', parts: [{ kind: 'text', id: 'run-home:2:0', text: 'I can build that for you.' }] }] } });
    if (path === '/api/home/digest') return route.fulfill({ status: 404, json: { detail: 'none' } });
    if (path === '/api/workspaces' && method === 'POST') { state.home.created++; return route.fulfill({ status: 201, json: { workspace_id: WS } }); }
    if (path === '/api/home') return route.fulfill({ json: { agents: [{ workspace_id: WS, name: 'Returns helper', status: state.step === 'live' ? 'live' : 'draft', version: null, spend: null }] } });
    if (path === '/api/workspaces') return route.fulfill({ json: { workspaces: [{ workspace_id: WS, client_agent_id: 'agent-1' }] } });
    if (path === '/api/feedback/settings') return route.fulfill({ json: { deployment: true, effective: true } });
    if (path === '/api/approvals' && method === 'GET') return route.fulfill({ json: state.approvals });
    if (/^\/api\/approvals\/[^/]+$/.test(path) && method === 'POST') return route.fulfill({ json: { approval_id: path.split('/').at(-1), revision: 2, status: 'approved' } });
    if (/^\/api\/runs\/[^/]+\/cancel$/.test(path)) return route.fulfill({ status: 202, json: {} });
    if (/^\/api\/sessions\/.+\/runs$/.test(path) && method === 'POST') {
      if (state.startReply) return route.fulfill({ status: state.startReply.status, json: state.startReply.json });
      state.run = runResult({ run_id: 'run-2', status: 'running', output: null }); state.runId = 'run-2';
      return route.fulfill({ status: 202, json: { run_id: 'run-2' } });
    }
    if (/^\/api\/workspaces\/[^/]+\/agent\/runs$/.test(path) && method === 'POST') {
      state.agentStarts.push(request.postDataJSON() ?? {});
      if (state.holdAgentStart) await state.holdAgentStart;
      return route.fulfill({ status: 202, json: { run_id: 'try-1' } }).catch(() => undefined);
    }
    if (/\/agent\/runs\/[^/]+$/.test(path)) return route.fulfill({ json: runResult({ run_id: path.split('/').at(-1), status: 'completed', output: 'You can return shoes within 30 days.' }) });
    if (/\/brain\/runs\/[^/]+$/.test(path)) return route.fulfill({ json: { ...state.run, run_id: path.split('/').at(-1) } });
    if (/^\/api\/runs\/try-/.test(path)) return route.fulfill({ json: runResult({ run_id: path.split('/').at(-1), output: 'You can return shoes within 30 days.' }) });
    if (path.startsWith('/api/runs/')) return route.fulfill({ json: { ...state.run, run_id: path.split('/')[3] } });
    if (!path.startsWith('/api/workspaces/')) return route.fulfill({ json: {} });
    // The decision routes, as the real host answers them: the person's click on the exact hash, refused for any other hash.
    if (path.endsWith('/designer/review/approval') && method === 'POST') {
      const body = request.postDataJSON() as { spec_hash: string };
      const current = (state.review.spec as { spec_hash?: string } | null)?.spec_hash;
      if (body.spec_hash !== current) return route.fulfill({ status: 409, json: { detail: 'The specification changed. Read the current review before answering.' } });
      state.review = { ...state.review, approval: { approved: true, rejected: false, event_id: 'ev-approve' }, can_approve: false,
        deliver: { clicked: false, event_id: null, available: true, reasons: [] } };
      return route.fulfill({ json: state.review });
    }
    if (path.endsWith('/designer/deliver') && method === 'POST') {
      const body = request.postDataJSON() as { spec_hash: string };
      const current = (state.review.spec as { spec_hash?: string } | null)?.spec_hash;
      if (body.spec_hash !== current) return route.fulfill({ status: 409, json: { detail: 'The specification changed. Read the current review before answering.' } });
      if (!(state.review.approval as { approved: boolean }).approved) return route.fulfill({ status: 409, json: { detail: 'This version is not ready to deliver: Approve this exact specification first' } });
      state.review = { ...state.review, deliver: { clicked: true, event_id: 'ev-deliver', available: false, reasons: [] } };
      state.live = liveView({ status: 'starting', step: 'Starting the agent' });
      return route.fulfill({ json: state.review });
    }
    // the strip's one read, projected from the same state as every other read
    if (path.endsWith(`/${WS}/next`)) return route.fulfill({ json: nextOf(WS, { review: state.review, live: state.live, read: 0, pageChoice: state.pageChoice,
      version: state.review.spec !== null ? (state.step === 'new-version' ? 2 : 1) : null, run: { ...state.run, run_id: state.runId },
      approvals: state.approvals }) });
    if (path.endsWith('/designer/page-choice')) return route.fulfill({ status: 200, json: state.pageChoice });
    if (path.endsWith('/designer/review')) return route.fulfill({ json: state.review });
    // The client's knowledge index exists once the designer has started (the page card needs it to read anything).
    if (path.endsWith('/designer/knowledge')) return route.fulfill({ json: { workspace_id: WS, index: 'client-knowledge', available: true, jobs: [], sources: [] } });
    if (path.endsWith('/designer/live')) return route.fulfill({ json: state.live });
    if (path.endsWith('/brain/transcript')) return route.fulfill({ json: state.transcript });
    if (path.endsWith('/files/design/proposed-spec.json')) return route.fulfill({ status: 404, json: { error: 'No saved proposal' } });
    if (path.endsWith('/project')) return route.fulfill({ status: 404, json: { error: 'No project files yet' } });   // Advanced › Files reads it
    if (path.endsWith('/quality/starters')) return route.fulfill({ json: { questions: [] } });
    if (path.endsWith('/improvement/history')) return route.fulfill({ json: { versions: [{ version: null, changes: [{ part: 'prompt', what: 'Replies in Persian when the customer writes in Persian', why: 'You asked', basis: 'client', evidence: 'Reply in Persian' }] }] } });
    if (path.endsWith('/improvement') || path.includes('/improvement/')) return route.fulfill({ json: path.endsWith('/alerts') ? [] : { improve: { action: 'nothing', reason: 'x' },
      new_set_version: { action: 'nothing', reason: 'x' }, weekly: { action: 'nothing', reason: 'x' }, weekly_scheduled: false, baseline_evaluation_id: null, candidates: [] } });
    if (path.endsWith('/conversations/numbers')) return route.fulfill({ status: 404, json: { detail: 'none' } });
    const extra = extraWorkspaceJson(path, WS);
    if (extra !== undefined) return route.fulfill({ json: extra });
    const built = state.review.spec !== null;
    return route.fulfill({ json: path.endsWith('/spec/current') ? { version: built ? (state.step === 'new-version' ? 2 : 1) : null, resolved: null }
      : path.endsWith('/composition') ? { report: { ok: false, refusals: [], composition: null, validation: null } }
      : path.endsWith('/mode') ? { session_id: `brain:${WS}`, selected_mode: 'work', updated_at: null }
      : path.endsWith('/status') ? { workspace_id: WS, client_agent_id: built ? 'agent-1' : null, name: 'Returns helper' }
      : path.endsWith('/quality') ? { report: null, coverage: { untested_tiles: [], untested_evidence_settings: null }, self_test: null }
      : path.endsWith('/sample-world') ? { detail: 'none' }
      : { workspace_id: WS, client_agent_id: built ? 'agent-1' : null } });
  });
  return state;
}

/** The build on the page was put live once: it is live now, or its owner stopped it. A self-test of it can run all the same. */
export function clickedBefore(state: JourneyState, now: 'live' | 'stopped') {
  state.review = { ...state.review, deliver: { clicked: true, event_id: 'ev-deliver', available: false, reasons: [] } };
  state.live = now === 'live' ? servingNow() : { ...liveView({ status: 'stopped', can_start: true }), version: servingNow().version };
}

/** The Tests read with the report of one finished self-test of 20 questions. */
export function testReport(evaluation: string, passed: number) {
  const totals = { passed, failed: 20 - passed, indeterminate: 0, invalid: 0, incomplete: 0, of: 20 };
  return { report: { evaluation_id: evaluation, phase: 'completed', current: { version: 'v1', totals, cost: { settled: 1, held: 0, currency: 'USD' }, active_time_s: 5,
    completed_at: '2026-12-20T10:00:00Z' }, baseline: null, net_passes: null, totals, by_source: {}, by_tile: {}, failures: [], failures_hidden: 0, regressions: [], fixed: [],
    untested_tiles: [], incomplete: false, incomplete_reason: null, gates: { complete: true, safety: true, easy: true, overall: true, regressions: true, overall_percent: 90,
      accepted_exceptions: [], eligible: true }, judge: { model: 'judge', calibrated: false, label: 'uncalibrated' }, accepted_risks: [], requires_version_approval: false },
  coverage: { untested_tiles: [], untested_evidence_settings: null }, self_test: null };
}

/** Move the host to another step (the page reads again on navigation). */
export function moveTo(state: JourneyState, step: Step) {
  Object.assign(state, stateOf(step));
}

/** the visitor token the team door hands out. */
export const TEAM_VISITOR = 'wst1.eyJ2IjoxfQ.c2ln';

/** The team door, as the host answers it: a session, one message, the answer. Records what the page sent. */
export async function teamDoor(page: Page, run: Record<string, unknown> = { state: 'done',
  answer: 'Three action items: send the quote, book the demo, share the notes.', citations: [] }) {
  const seen: { path: string; method: string; headers: Record<string, string> }[] = [];
  await page.route(url => url.pathname.startsWith(`/api/workspaces/${WS}/team-chat/`), route => {
    const request = route.request();
    const path = new URL(request.url()).pathname.replace(`/api/workspaces/${WS}/team-chat/widget/v1`, '');
    seen.push({ path, method: request.method(), headers: request.headers() });
    if (path === '/config') return route.fulfill({ json: { public_key: 'gl0123456789abcdef012345', title: 'Client call notes', language: 'auto',
      direction: 'auto', signed_identity: false, max_input_chars: 4000, feedback: true, starters: null } });
    if (path === '/session') return route.fulfill({ status: 201, json: { token: TEAM_VISITOR, expires_at: Math.floor(Date.now() / 1000) + 3600, identified: true } });
    if (path === '/messages') return route.fulfill({ status: 202, json: { run_id: 'run-t1', conversation_id: 'c'.repeat(24) } });
    if (path.endsWith('/events')) return route.fulfill({ status: 200, headers: { 'Content-Type': 'text/event-stream' }, body: 'event: refresh\ndata: {}\n\n' });
    if (path.startsWith('/runs/')) return route.fulfill({ json: { run_id: 'run-t1', ...run } });
    return route.fulfill({ status: 404, json: { error: 'not found' } });
  });
  return seen;
}
