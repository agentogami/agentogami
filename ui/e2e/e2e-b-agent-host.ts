import type { Page } from '@playwright/test';
import type { Blueprint, BlueprintTile, ProjectView, QualityReport, QualityTotals } from '../src/api/generated';
import { viewStorageKey } from '../src/store/viewKey';
import { nextOf } from './next-fixture';

// Shared host fixture of the Agent page specs (M6 part B): the host is answered at the network edge.
export const wid = 'ws_123456789abc';
export const token = 'm6b-test-token';
export const NOW = 'a1b2'.repeat(16);   // a version that is a raw 64-hex hash
export const OLD = 'c3d4'.repeat(16);

export const tile = (key: BlueprintTile['key'], patch: Partial<BlueprintTile>): BlueprintTile => ({
  key, state: 'drafted', summary: key, explanation: key, origin: 'Saved design', evidence: null, action: null, ...patch });
export const tiles: BlueprintTile[] = [
  tile('purpose', { state: 'verified', summary: 'Your purpose is confirmed.', explanation: 'Your completed confirmation matches the exact saved needs.', origin: 'Your saved needs' }),
  tile('knowledge', { state: 'verified', summary: 'Reads Return policy page', explanation: 'This agent reads only the sources listed in its design, and each one must be ready in this workspace.',
    origin: 'Knowledge sources of this workspace' }),
  tile('connections', { state: 'needs_you', summary: 'Orders database · needs a key', action: 'add_key',
    explanation: 'Use the connection card in chat. Its destination and current credential revision must match a passed test.', origin: 'Owned connection requests' }),
  tile('actions', { summary: '2 checked tools · 1 read tools', explanation: 'Tools and effect classes were checked against the current server catalog. This grants no permission to run an action.',
    origin: 'Current composition check' }),
  tile('guardrails', { summary: 'Read and suggest · 12 model requests per run · 5.00 USD per run', origin: 'Current composition check',
    explanation: 'The current composition supplies this profile, its exact run limits and approval rules.' }),
  // A sentence this build does not know is the host's own text: shown as written, never translated.
  tile('model', { summary: 'A new host sentence nobody translated yet', explanation: 'Another unknown explanation.', origin: 'Some new origin' })];
export const blueprint: Blueprint = {
  source_hash: null, spec_hash: null, build_identity: null, changed_since_build: false, tiles, ready_count: 2, attention_count: 1, fingerprint: 'sha256:' + 'b'.repeat(64),
  steps: [{ key: 'describe', state: 'verified', summary: 'Your purpose is confirmed.' }, { key: 'design', state: 'verified', summary: 'Current composition checked.' },
    { key: 'build', state: 'verified', summary: 'Current approved build.' },
    { key: 'test', state: 'needs_you', summary: '8 of 9 test questions passed. Open Quality to see what did not pass.' },
    { key: 'live', state: 'unavailable', summary: 'Not live yet.' }],
  missing: ['Connections: Orders database · needs a key', 'Model: A new host sentence nobody translated yet'] };

export const totals = (passed: number, of: number, failed = 0): QualityTotals => ({ passed, failed, indeterminate: 0, invalid: 0, incomplete: 0, of });
export const report: QualityReport = {
  evaluation_id: 'eval-opaque-id-9f3', phase: 'completed',
  current: { version: NOW, totals: totals(38, 42, 4), cost: { settled: 12_340_000, held: 0, currency: 'USD' }, active_time_s: 125, completed_at: '2026-10-17T08:00:00+00:00' }, took_s: 125,
  baseline: { version: OLD, totals: totals(35, 42, 7), cost: { settled: 9_000_000, held: 0, currency: 'USD' }, active_time_s: 100, completed_at: '2026-10-16T08:00:00+00:00' },
  net_passes: 3, totals: totals(38, 42, 4), by_source: { client: totals(31, 35, 4), safety: totals(7, 7) }, by_tile: { knowledge: totals(20, 24, 4), actions: totals(18, 18) },
  failures: [{ id: 'case-1', name: 'What is the refund window?', source: 'client', tile: 'knowledge', difficulty: 'hard', result: 'failed', incomplete: false, mode: 'answer',
    before: 'passed', why: ['"The answer says 14 days but the policy says 30."'], expected_kind: 'answer', expected: ['Refunds take 30 days.'], answer: 'Refunds take 14 days.' }],
  failures_hidden: 1, regressions: [{ id: 'case-r', name: 'Can I change my address?', tile: 'knowledge', before: 'passed', after: 'failed' }],
  fixed: [{ id: 'case-f', name: 'Where is my parcel?', tile: 'knowledge', before: 'failed', after: 'passed' }],
  untested_tiles: ['connections'], incomplete: false, incomplete_reason: null,
  gates: { complete: true, safety: true, easy: true, overall: true, regressions: false, overall_percent: 80, accepted_exceptions: [], eligible: false },
  judge: { model: 'judge-model', calibrated: false, label: 'uncalibrated' }, accepted_risks: [], requires_version_approval: true };

export const review = { workspace_id: wid, current_phase: 'review', approval: { approved: false, rejected: false, event_id: null },
  deliver: { clicked: false, event_id: null, available: false, reasons: ['Your click puts it live'] }, can_approve: false, can_accept_risk: [],
  blockers: ['Quality gate: regressions'], draft: null, sources: [{ key: 'Return policy page', kind: 'knowledge', state: 'pending' }],
  phases: [{ phase: 'understand', label: 'Understand', status: 'passed', reasons: [] }, { phase: 'self_test', label: 'Self-test', status: 'open', reasons: ['Two questions still fail'] },
    { phase: 'deliver', label: 'Go live', status: 'blocked', reasons: [] }],
  spec: { client_id: 'c', name: wid, version: NOW, spec_hash: 'f'.repeat(64) },
  gates: { evaluation_id: 'e1', report_sha256: 'a'.repeat(64), phase: 'completed', gates: {}, failing: [], eligible: false, accepted_exceptions: [], passed: 38, of: 42 },
  evidence: [{ setting: 'Reply style', value: 'Short answers', kind: 'client_words', evidence: 'Keep it short please' }] };

// GET /api/workspaces/{id}/project (agentogami/hosts/project_record.py:ProjectView): the Files tab of the Advanced view opens on PROJECT.md.
export const project: ProjectView = {
  workspace_id: wid, path: 'PROJECT.md', markdown: '# Returns helper: project record\n',
  platform: { name: 'Returns helper', header: [], purpose: null, purpose_confirmed_at: null, build: null, build_approved_at: null, self_test: null,
    live: 'not live', timeline: [], timeline_hidden: 0 },
  designer: { now: '', why: [], unreadable: false, earlier_decisions: null, earlier_briefing: null } };

/** `answer` gives a spec its own reply for a path (and a status); anything it returns undefined for is answered as usual. */
export type Answer = { status?: number; json: unknown } | undefined;
export type Options = { advanced?: boolean; connection?: BlueprintTile['state']; answer?: (path: string, method: string) => Answer };

export async function host(page: Page, options: Options = {}) {
  const errors: string[] = [];
  page.on('pageerror', error => errors.push(error.message));
  await page.addInitScript(([value, key, advanced]) => {
    localStorage.setItem('agentogami_token', value);
    if (advanced) localStorage.setItem(key, 'advanced');
  }, [token, viewStorageKey(token), Boolean(options.advanced)] as const);
  await page.route('**/api/admin/tenants', route => route.fulfill({ status: 403, json: { detail: 'operator only' } }));
  await page.route('**/api/home', route => route.fulfill({ json: { agents: [{ workspace_id: wid, name: 'Returns helper', status: 'draft', version: null, spend: null }] } }));
  await page.route('**/api/workspaces', route => route.fulfill({ json: { workspaces: [{ workspace_id: wid, client_agent_id: 'agent-old' }] } }));
  await page.route(url => url.pathname === '/api/inbox', route => route.fulfill({ json: { count: 0, approvals: [], questions: [] } }));
  await page.route('**/api/feedback/settings*', route => route.fulfill({ json: { deployment: true, workspace: null, effective: true } }));
  await page.route('**/api/credentials', route => route.fulfill({ json: { credentials: [] } }));
  await page.route('**/api/workspaces/*/**', route => {
    const url = new URL(route.request().url());
    const path = url.pathname;
    if (/\/files\//.test(path)) return route.fulfill({ status: 404, json: { error: 'No saved proposal' } });
    const custom = options.answer?.(path, route.request().method());
    if (custom !== undefined) return route.fulfill({ status: custom.status ?? 200, json: custom.json });
    const bp = options.connection ? { ...blueprint, tiles: blueprint.tiles.map(item => item.key === 'connections' ? { ...item, state: options.connection! } : item) } : blueprint;
    return route.fulfill({ json: path.endsWith('/brain/transcript') ? { session_id: `brain:${wid}`, latest_run_id: null, messages: [] }
      : path.endsWith('/blueprint') ? bp
      : path.endsWith('/mode') ? { session_id: `brain:${wid}`, selected_mode: 'chat', updated_at: null }
      : path.endsWith('/composition') ? { knowledge_indexes: [], connectors: [], credential_refs: [], skills: [],
          report: { ok: false, refusals: [], composition: null, validation: null } }
      : path.endsWith('/designer/review') ? review
      : path.endsWith(`/${wid}/next`) ? nextOf(wid, { version: 2,   // the strip's one read, from the same review the page is given
        review: options.answer?.(path.replace(/next$/, 'designer/review'), 'GET')?.json ?? review })
      : path.endsWith('/designer/knowledge') ? { workspace_id: wid, index: 'client-knowledge', available: false, jobs: [] }
      : path.endsWith('/purpose') ? { workspace_id: wid, confirmed: false, understanding: null, subject_ref: null, event_id: null }
      : path.endsWith('/status') ? { schema: 1, workspace_id: wid, name: 'Returns helper', stage: 'design', client_agent_id: 'agent-1', spec_current: null,
        updated_at: '2026-10-17T08:00:00Z', gates: {}, dirty: {} }
      : path.endsWith('/project') ? project
      : path.endsWith('/quality/starters') ? { questions: [] }
      : path.endsWith('/quality/cases') ? { evaluation_id: null, set_version: null, settings: { overall_percent: 80, checkers: [] }, by_source: {}, cases_hidden: 0, cases: [] }
      : path.endsWith('/quality') ? { report, coverage: { untested_tiles: ['connections', 'actions'], untested_evidence_settings: null }, self_test: null }
      : path.endsWith('/sample-world') ? { provenance: 'synthetic:agentogami-demo-v1', made_up: true, built: true,
        tables: [{ name: 'orders', columns: ['id', 'status'], rows: [{ id: 1, status: 'pending' }] }] }
      : path.endsWith('/improvement/alerts') ? []
      : path.endsWith('/improvement') ? { improve: { action: 'start_improvement', reason: 'The latest self-test ran on the current test set, so this agent can be improved now.' },
        new_set_version: { action: 'nothing', reason: 'x' }, weekly: { action: 'nothing', reason: 'x' }, weekly_scheduled: false, baseline_evaluation_id: 'e1', candidates: [] }
      : path.endsWith('/spec/current') ? { version: 2, resolved: { v: 1, enabled_cards: ['faq', 'search'], auto_enabled: [] } }
      : path.endsWith('/spec-diffs') ? { diffs: ['v1-v2'] }
      : path.endsWith('/spec-diffs/v1-v2') ? { from: 1, to: 2, schema: 1, cards: { added: ['search'], removed: [] },
        dials: { changed: [{ key: 'temperature', from: 0.2, to: 0.5 }] }, system_prompt_changed: true, evidence: { driven_by: 'confirmation' } }
      : path.endsWith('/tools/execution-tasks') ? { tasks: [] }
      : path.endsWith('/tools') ? { tools: [{ name: 'refund_lookup', version: 1, versions: [1], manifest: { name: 'refund_lookup', version: 1,
        purpose: 'Look up a refund by order number', side_effects: true, secret_refs: ['shop-db'], egress: ['api.shop.example'], dependencies: [], reads: [], writes: [],
        traces_to: ['refund policy'] }, code: 'print(1)', tests: 'assert True', code_diff: null, approval_hash: 'h1', tests_passed: true,
        sandbox_report: { ok: true, exit_code: 0, stdout: '3 passed', stderr: '' }, approved: false, registered: false }] }
      : path.endsWith('/vault') ? { secrets: [{ workspace_id: wid, name: 'shop-db', kind: 'db_dsn', scopes: ['read'], created_at: '2026-10-17T08:00:00Z',
        rotated_at: null, revoked: false, last_test: { ok: true, at: '2026-10-17T08:00:00Z', error: null }, backend: 'local', destination: null, ref: 'vault:shop-db' }] }
      : path.endsWith('/deletion') || path.includes('/deletion/') ? { detail: 'not here' }
      : { workspace_id: wid, client_agent_id: null } });
  });
  await page.route('**/v1/**', route => route.fulfill({ json: { tools: [], secrets: [], diffs: [], choices: [], content: '', pending: [], agents: [], workspaces: [] } }));
  return errors;
}

