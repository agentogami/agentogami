import type { Page } from '@playwright/test';

/**
 * Read routes the Agent page added after these fixtures were written (05.25/05.26/05.37):
 * the live blueprint, the purpose question and the Tools tab. A fixture that answers every
 * workspace read with one generic object makes those panels fail, so each gets a valid empty
 * answer here. A spec's own route for the same path still wins when it registers it later.
 */
const tiles = (['purpose', 'knowledge', 'connections', 'actions', 'guardrails', 'model'] as const).map(key => ({
  key, state: 'not_started' as const, summary: `${key} not started`, explanation: 'Nothing is saved for this yet.', origin: 'fixture',
}));
const steps = (['describe', 'design', 'build', 'test', 'live'] as const).map(key => ({
  key, state: 'not_started' as const, summary: `${key} not started`,
}));

/** 05.59: what the host answers for `GET /designer/page-choice` when the brain has mapped no site (null). A catch-all that answered it
 * with a generic object would now show the honest "could not be loaded" error (owner bug 2026-11-01: that read must never fail silently). */
export const NO_SITE_MAP = { status: 200, json: null };
export const isPageChoice = (path: string) => path.endsWith('/designer/page-choice');

/** The JSON for a workspace read this fixture covers, or undefined for the spec's own routes. */
export function extraWorkspaceJson(path: string, workspace: string): unknown {
  if (path.endsWith('/blueprint')) return { source_hash: null, spec_hash: null, build_identity: null,
    changed_since_build: false, tiles, steps, ready_count: 0, missing: [], attention_count: 0, fingerprint: 'fixture-blueprint' };
  if (path.endsWith('/purpose')) return { workspace_id: workspace, confirmed: false, understanding: null, subject_ref: null, event_id: null };
  // 05.37/05.38: the designer's review and knowledge cards have nothing to show in a fixture that does not test them.
  if (path.endsWith('/designer/review')) return { workspace_id: workspace, phases: [], current_phase: null, sources: [], spec: null,
    gates: null, approval: { approved: false, rejected: false, event_id: null },
    deliver: { clicked: false, event_id: null, available: false, reasons: [] }, can_approve: false, can_accept_risk: [],
    blockers: [], evidence: [], draft: null };
  if (path.endsWith('/designer/knowledge')) return { workspace_id: workspace, index: 'client-knowledge', available: false, jobs: [] };
  // the strip's one read: a draft with nothing built and no designer turn yet
  if (path.endsWith(`/${workspace}/next`)) return { workspace_id: workspace, open_cards: [] };
  if (path.endsWith('/tools/execution-tasks')) return { tasks: [] };
  if (path.endsWith('/tools')) return { tools: [] };
  if (path.endsWith('/vault')) return { secrets: [] };
  return undefined;
}

/** For specs without a catch-all: answer only the added reads. */
export async function installApiFixtures(page: Page, workspace: string): Promise<void> {
  await page.route(url => url.pathname.startsWith('/api/workspaces/'), route => {
    const json = extraWorkspaceJson(new URL(route.request().url()).pathname, workspace);
    return json === undefined ? route.fallback() : route.fulfill({ json });
  });
}

/**
 * Everything else the Agent page's Design tab reads besides the session mode, for specs that
 * only care about the mode control. Register it before the spec's own routes.
 */
export async function installDesignReads(page: Page, workspace: string): Promise<void> {
  // Studio asks for the person's background tasks; a page that says nothing about them has none.
  await page.route(url => url.pathname === '/api/tasks', route => route.fulfill({ json: { tasks: [], can_control: false } }));
  await page.route(url => url.pathname === '/api/inbox', route => route.fulfill({ json: { count: 0, approvals: [], questions: [] } }));
  await page.route(url => url.pathname.startsWith('/api/workspaces/'), route => {
    const path = new URL(route.request().url()).pathname;
    if (path.endsWith('/mode')) return route.fallback();
    if (isPageChoice(path)) return route.fulfill(NO_SITE_MAP);
    const extra = extraWorkspaceJson(path, workspace);
    if (extra !== undefined) return route.fulfill({ json: extra });
    if (path.endsWith('/files/design/proposed-spec.json')) return route.fulfill({ status: 404, json: { error: 'No saved proposal' } });
    return route.fulfill({ json: path.endsWith('/brain/transcript') ? { session_id: `brain:${workspace}`, latest_run_id: null, messages: [] }
      : path.endsWith('/spec/current') ? { version: null, resolved: null }
      : path.endsWith('/composition') ? { report: { ok: false, refusals: [], composition: null, validation: null } }
      : { workspace_id: workspace, client_agent_id: null } });
  });
}
