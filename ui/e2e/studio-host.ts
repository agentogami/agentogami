import type { Page, Route } from '@playwright/test';

// The Studio shell's backend, MOCKED in the browser with page.route: the session, Home, the inbox and the operator check, and the two
// billing reads Studio itself makes (the public catalog, which says whether a host plugin has billing on, and the balance). Studio has
// no billing screens of its own; a build that brings them mocks its own routes. Nothing here talks to a real host.
export const catalog = {
  project: 'sample', currency: 'usd', unit: 'credits', free_plan: 'free',
  plans: [{ key: 'free', name: 'Free', rank: 0, allowance: 0, features: {}, prices: {}, trial_days: null, description: null }],
  credits: { name: 'Credits', packs: [], expire_after_days: null, require_subscription: false },
};

export const statusOf = (over: Record<string, unknown> = {}) => ({
  account_id: 'user:1', plan: catalog.plans[0], subscription: null,
  allowance: { plan: 'free', total: 0, used: 0, remaining: 0, window_start: null, resets_at: null, suspended: false },
  credits: 8800, held: 0, available: 8800, unit: 'credits', features: {}, next_credit_expiry: null, trial_available: false, ...over,
});

export type RefusalShape = 'detail' | 'library' | 'gateway';
export const refusalBody = (shape: RefusalShape, code: string) => {
  const message = 'Not enough credits';
  if (shape === 'library') return { error: code, message };
  if (shape === 'gateway') return { error: { code, message } };
  return { detail: { code, message } };
};
export type Call = { method: string; path: string; body: unknown; query: string };
export type Host = {
  signedIn: boolean; billing: boolean; operator: boolean; google: boolean;
  status: ReturnType<typeof statusOf>;
  /** The answer to POST /api/home/runs; a 402 code is a payment-needed answer. */
  homeRun: { status: number; code?: string; shape?: RefusalShape };
  calls: Call[];
};

const wire = (state: Host, route: Route): Promise<void> => {
  const request = route.request();
  const url = new URL(request.url());
  const path = url.pathname.replace('/api/billing', '');
  const method = request.method();
  let body: unknown = null;
  try { body = request.postDataJSON(); } catch { body = null; }
  state.calls.push({ method, path, body, query: url.search });
  const authed = state.signedIn || Boolean(request.headers()['authorization']);
  if (!state.billing) return route.fulfill({ status: 404, json: { detail: 'Not Found' } });
  if (method === 'GET' && path === '/plans') return route.fulfill({ json: catalog });
  if (!authed) return route.fulfill({ status: 401, json: { detail: 'Not authenticated' } });
  if (method === 'GET' && path === '/status') return route.fulfill({ json: state.status });
  return route.fulfill({ status: 404, json: { detail: 'Not Found' } });
};

/** Mocks everything the Studio shell calls. Returns the state the test can change and inspect (`calls`, the billing reads). */
export async function host(page: Page, over: Partial<Host> = {}): Promise<Host> {
  const state: Host = { signedIn: true, billing: true, operator: false, google: true, status: statusOf(), homeRun: { status: 202 }, calls: [], ...over };
  await page.route('**/v1/**', route => route.fulfill({ json: { pending: [], agents: [], workspaces: [], messages: [], choices: [] } }));
  await page.route(/\/api\//, async route => {
    const url = new URL(route.request().url());
    if (!url.pathname.startsWith('/api/')) return route.continue();   // the regex also matches /src/api/*.ts
    const path = url.pathname;
    const authed = state.signedIn || Boolean(route.request().headers()['authorization']);
    if (path.startsWith('/api/billing/')) return wire(state, route);
    if (path === '/api/auth/session') return route.fulfill({ json: { google: state.google, signed_in: state.signedIn, email: state.signedIn ? 'sam@example.com' : null, name: state.signedIn ? 'Sam Rivers' : null } });
    if (path === '/api/admin/tenants') return state.operator ? route.fulfill({ json: { tenants: [{ tenant_id: 't1', runs: [], operations: [], approvals: [], pending_approvals: 0, expired_pending_approvals: 0, budget_scopes: [],
      ledger: { state: 'unavailable', data: null, reason: 'n' }, residency: { state: 'unavailable', data: null, reason: 'n' }, admission: { state: 'unavailable', data: null, reason: 'n' },
      workspaces: { state: 'unavailable', data: null, reason: 'n' } }] } }) : route.fulfill({ status: 404, json: { detail: 'Not Found' } });
    if (path === '/api/home') return authed ? route.fulfill({ json: { agents: [] } }) : route.fulfill({ status: 401, json: { error: 'unauthorized' } });
    if (path === '/api/home/transcript') return route.fulfill({ json: { session_id: 'home:fixture', latest_run_id: null, messages: [] } });
    if (path === '/api/home/runs' && route.request().method() === 'POST') {
      if (state.homeRun.status === 402) return route.fulfill({ status: 402, json: refusalBody(state.homeRun.shape ?? 'detail', state.homeRun.code ?? '') });
      return route.fulfill({ status: 202, json: { run_id: 'run_1' } });
    }
    if (path === '/api/inbox') return route.fulfill({ json: { approvals: [], questions: [], count: 0 } });
    if (path === '/api/feedback/settings') return route.fulfill({ json: { deployment: true, effective: true } });
    return route.fulfill({ status: 404, json: { detail: 'Not Found' } });
  });
  return state;
}
