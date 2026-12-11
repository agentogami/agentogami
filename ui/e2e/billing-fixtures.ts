import type { Page, Route } from '@playwright/test';

//  / spec B7. THE BILLING BACKEND IS MOCKED HERE: every /api/billing/* call is answered by page.route with the shapes of billingkit 0.2.0
// (contrib/fastapi.py, _async/growth_api.py, types.py) and the platform's 402 body. Nothing talks to a real host or to Stripe. Integration
// journeys against the real host come after the backend wiring is merged.
export const catalog = {
  project: 'agentogami', currency: 'usd', unit: 'credits', free_plan: 'free',
  plans: [
    { key: 'free', name: 'Free', rank: 0, allowance: 0, features: { live_agents: 0, developer_api: false, free_once_credits: 10000 }, prices: {}, trial_days: null, description: null },
    { key: 'pro', name: 'Pro', rank: 1, allowance: 45000, features: { live_agents: 3, developer_api: true }, prices: { month: '49', year: '490' }, trial_days: null, description: null },
    { key: 'max', name: 'Max', rank: 2, allowance: 150000, features: { live_agents: 10, developer_api: true }, prices: { month: '149', year: '1490' }, trial_days: null, description: null },
    { key: 'ultra', name: 'Ultra', rank: 3, allowance: 450000, features: { live_agents: 30, developer_api: true }, prices: { month: '399', year: '3990' }, trial_days: null, description: null },
  ],
  credits: { name: 'One-time credits', packs: [
    { key: 'flex_20k', name: '20,000 one-time credits', credits: 20000, price: '30' },
    { key: 'flex_55k', name: '55,000 one-time credits', credits: 55000, price: '75' },
    { key: 'flex_160k', name: '160,000 one-time credits', credits: 160000, price: '200' },
  ], expire_after_days: 365, require_subscription: false },
};

const prices = (campaign: boolean) => catalog.plans.filter(plan => plan.key !== 'free').flatMap(plan => (['month', 'year'] as const).map(interval => {
  const price = plan.prices[interval]!;
  const off = campaign ? (interval === 'month' ? 30 : 40) : 0;
  return off ? { plan: plan.key, interval, price, discount_percent: String(off), first_payment: (Number(price) * (100 - off) / 100).toFixed(2), source: 'campaign',
    campaign: 'Black Friday', ends_at: '2026-12-01T08:00:00+00:00' }
    : { plan: plan.key, interval, price, discount_percent: null, first_payment: price, source: null };
}));

export const offersWith = (campaign: boolean, referral: { code: string; affiliate: string } | null = null) => ({
  campaigns: campaign ? [{ id: 'cmp1', name: 'Black Friday', description: 'Our biggest sale of the year', discount: { month: '30', year: '40' }, plans: null, ends_at: '2026-12-01T08:00:00+00:00' }] : [],
  referral, prices: prices(campaign),
});

export const statusOf = (over: Record<string, unknown> = {}) => ({
  account_id: 'user:1', plan: catalog.plans[0], subscription: null,
  allowance: { plan: 'free', total: 0, used: 0, remaining: 0, window_start: '2026-11-01T00:00:00+00:00', resets_at: '2026-12-01T00:00:00+00:00', suspended: false },
  credits: 8800, held: 0, available: 8800, unit: 'credits', features: {}, next_credit_expiry: null, trial_available: true, ...over,
});
export const proStatus = () => statusOf({
  plan: catalog.plans[1],
  subscription: { id: 'sub_1', status: 'active', plan: 'pro', interval: 'month', current_period_end: '2026-12-01T00:00:00+00:00', cancel_at_period_end: false, trial_end: null, entitled: true, pending_change: null },
  allowance: { plan: 'pro', total: 45000, used: 9000, remaining: 36000, window_start: '2026-11-01T00:00:00+00:00', resets_at: '2026-12-01T00:00:00+00:00', suspended: false },
  credits: 10000, available: 46000,
});

const affiliateRecord = (status = 'active') => ({ id: 'aff1', code: 'jane', name: 'Jane Creator', email: 'jane@example.com', account_id: 'user:1', status,
  payout_method: null as string | null, payout_details: {} as Record<string, string>, clicks: 14, created_at: '2026-10-20T10:00:00+00:00' });
const earnings = { currency: 'usd', pending: 3000, available: 4500, processing: 0, paid: 12000, lifetime: 19500,
  pending_display: '30.00', available_display: '45.00', processing_display: '0.00', paid_display: '120.00', lifetime_display: '195.00' };
const sale = (id: string, status: string) => ({ id, kind: 'sale', status, plan: 'pro', interval: 'month', sale_amount: 3675, sale_amount_display: '36.75', rate: '40', amount: 1470,
  amount_display: '14.70', reversed_amount: 0, currency: 'usd', customer: 'a***@example.com', created_at: '2026-10-25T10:00:00+00:00', available_at: '2026-11-24T10:00:00+00:00',
  payout_id: null, note: null, affiliate_id: 'aff1' });

/** The three 402 bodies: the platform's `detail` object, billingkit's flat `error` + `message`, the agent gateway's `error` object. */
export type RefusalShape = 'detail' | 'library' | 'gateway';
export const refusalBody = (shape: RefusalShape, code: string, message = 'Not enough credits') => {
  if (shape === 'library') return { error: code, message };
  if (shape === 'gateway') return { error: { code, message } };
  return { detail: { code, message, upgrade_url: 'https://app.agentogami.com/pricing' } };
};
export type Call = { method: string; path: string; body: unknown; query: string };
export type Host = {
  signedIn: boolean; billing: boolean; operator: boolean; google: boolean;
  status: ReturnType<typeof statusOf>; campaign: boolean; referral: { code: string; affiliate: string } | null;
  affiliate: ReturnType<typeof affiliateRecord> | null; payoutDetails: Record<string, string>;
  /** The answer to POST /api/home/runs; a 402 code makes the home page open the global dialog. */
  homeRun: { status: number; code?: string; shape?: RefusalShape; message?: string };
  /** the catalog's `require_subscription` (the variant that keeps one-time credits for paid plans) and a failing credits checkout. */
  requireSubscription: boolean; packCheckoutFails: boolean;
  checkoutUrl: string; calls: Call[]; dueRows: unknown[]; payouts: Record<string, unknown>[];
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
  const json = (data: unknown, status = 200) => route.fulfill({ status, json: data });
  const gone = (error = 'not_found') => json({ error, message: error }, 404);
  const noAuth = () => json({ detail: 'Not authenticated' }, 401);
  const checkout = state.checkoutUrl || `${url.origin}/__stripe/checkout/cs_test`;

  if (!state.billing) return route.fulfill({ status: 404, json: { detail: 'Not Found' } });
  if (method === 'GET' && path === '/plans') return json({ ...catalog, credits: { ...catalog.credits, require_subscription: state.requireSubscription } });
  if (method === 'GET' && path === '/offers') return json(offersWith(state.campaign, state.referral));
  if (method === 'POST' && path === '/referrals/click') return json({ valid: (body as { code?: string })?.code === 'jane', code: 'jane', affiliate: 'Jane Creator' });
  if (!authed) return noAuth();
  if (method === 'GET' && path === '/status') return json(state.status);
  if (method === 'GET' && path === '/usage') return json([{ id: 'u1', action: null, requested: 120, charged: 120, shortfall: 0, created_at: '2026-11-01T09:00:00+00:00' }]);
  if (method === 'POST' && path === '/referrals') return json({ attached: true, expires_at: '2026-12-01T00:00:00+00:00', status: 'attributed' });
  if (method === 'POST' && path === '/checkout') return json({ url: checkout, session_id: 'cs_test_1' });
  if (method === 'POST' && path === '/credits/checkout' && state.packCheckoutFails) return json({ error: 'unexpected', message: 'boom' }, 502);
  if (method === 'POST' && path === '/credits/checkout') return json({ url: checkout, session_id: 'cs_test_2' });
  if (method === 'POST' && path === '/checkout/confirm') return json(proStatus());
  if (method === 'POST' && path === '/portal') return json({ url: checkout });
  if (method === 'POST' && path === '/change-plan') return json({ outcome: 'applied', plan: (body as { plan: string }).plan, interval: 'month', effective_at: null, invoice_url: null });
  if (method === 'POST' && path === '/cancel') {
    state.status = { ...state.status, subscription: { ...(state.status.subscription as object), cancel_at_period_end: true } } as never;
    return json({ outcome: 'canceled', plan: null, interval: null, effective_at: '2026-12-01T00:00:00+00:00', invoice_url: null });
  }
  if (method === 'POST' && path === '/resume') {
    state.status = { ...state.status, subscription: { ...(state.status.subscription as object), cancel_at_period_end: false } } as never;
    return json({ outcome: 'resumed', plan: 'pro', interval: 'month', effective_at: null, invoice_url: null });
  }

  // the affiliate's own dashboard
  if (path === '/affiliate' && method === 'GET') {
    if (!state.affiliate) return gone();
    const a = { ...state.affiliate, payout_details: state.payoutDetails };
    return json({ affiliate: a, link: 'https://app.agentogami.com/?ref=jane',
      program: { attribution_days: 30, hold_days: 30, min_payout: '50', commission_payments: 1, payout_methods: ['paypal', 'etransfer', 'wire'],
        terms: [{ plan: 'pro', interval: 'month', customer_discount: '25', commission: '40' }, { plan: 'pro', interval: 'year', customer_discount: '35', commission: '30' }] },
      stats: { clicks: 14, signups: 5, customers: 2, earnings }, commissions: [sale('c1', 'pending'), sale('c2', 'available')],
      payouts: [{ id: 'p0', affiliate_id: 'aff1', amount: 12000, amount_display: '120.00', currency: 'usd', status: 'paid', method: 'paypal', reference: 'PP-7XK', note: null, created_at: '2026-09-05T00:00:00+00:00', paid_at: '2026-09-06T00:00:00+00:00' }] });
  }
  if (path === '/affiliate/apply' && method === 'POST') { state.affiliate = affiliateRecord('pending'); return json(state.affiliate); }
  if (path === '/affiliate/payout' && method === 'PUT') {
    const input = body as { method: string; details: Record<string, string> };
    state.payoutDetails = input.details;
    state.affiliate = { ...(state.affiliate ?? affiliateRecord()), payout_method: input.method };
    return json({ ...state.affiliate, payout_details: input.details });
  }

  // admin
  if (path.startsWith('/admin/')) {
    if (!state.operator) return gone();
    if (path === '/admin/summary') return json({ enabled: true, referrals: { signups: 5, customers: 2 }, commissions: earnings, live_campaigns: ['Black Friday'] });
    if (path === '/admin/program' && method === 'GET') return json(program);
    if (path === '/admin/program' && method === 'PATCH') { program = { ...program, settings: { ...program.settings, ...(body as object) } }; return json(program); }
    if (path === '/admin/program/reset') return json(program);
    if (path === '/admin/campaigns' && method === 'GET') return json([campaignRow]);
    if (path === '/admin/campaigns' && method === 'POST') return json({ ...campaignRow, id: 'cmp2', name: (body as { name: string }).name });
    if (path.startsWith('/admin/campaigns/') && method === 'PATCH') return json({ ...campaignRow, active: false, live: false });
    if (path === '/admin/affiliates' && method === 'GET') return json([adminAffiliate]);
    if (path === '/admin/affiliates' && method === 'POST') return json({ ...adminAffiliate, id: 'aff2', name: (body as { name: string }).name });
    if (path === '/admin/affiliates/aff1' && method === 'GET') return json({ ...adminAffiliate, link: 'https://app.agentogami.com/?ref=jane', stats: { clicks: 14, signups: 5, customers: 2, earnings } });
    if (path.startsWith('/admin/affiliates/') && path.endsWith('/adjustments')) return json(sale('adj', 'available'));
    if (path.startsWith('/admin/affiliates/') && method === 'PATCH') return json(adminAffiliate);
    if (path === '/admin/commissions') return json([sale('c1', 'pending'), sale('c2', 'available')]);
    if (path.endsWith('/approve') || path.endsWith('/reject')) return json(sale('c1', 'available'));
    if (path === '/admin/payouts/due') return json(state.dueRows);
    if (path === '/admin/payouts' && method === 'GET') return json(state.payouts);
    if (path === '/admin/payouts' && method === 'POST') {
      const made = { id: 'p1', affiliate_id: 'aff1', amount: 4500, amount_display: '45.00', currency: 'usd', status: 'pending', method: 'paypal', reference: null, note: null,
        created_at: '2026-11-01T10:00:00+00:00', paid_at: null, details: { email: 'jane.pay@example.com' } };
      state.payouts = [made, ...state.payouts]; state.dueRows = []; return json(made);
    }
    if (path.endsWith('/paid')) {
      state.payouts = state.payouts.map(row => row.id === 'p1' ? { ...row, status: 'paid', reference: (body as { reference: string }).reference } : row);
      return json(state.payouts[0]);
    }
    if (path.endsWith('/cancel')) return json({ ...state.payouts[0], status: 'canceled' });
  }
  return gone();
};

const campaignRow = { id: 'cmp1', name: 'Black Friday', description: 'Our biggest sale of the year', discount: { month: '30', year: '40' }, plans: null,
  starts_at: '2026-11-27T00:00:00+00:00', ends_at: '2026-12-01T08:00:00+00:00', active: true, redemptions: 3, live: true };
// The admin read of an affiliate carries the payout details (billingkit's admin view); the Affiliates tab must never draw them.
const adminAffiliate = { ...affiliateRecord(), payout_method: 'paypal', payout_details: { email: 'secret.pay@example.com' }, notes: null, terms: { commission: { month: '50' } } };
const settings = { enabled: true, discount: { month: '25', year: '35' }, commission: { month: '40', year: '30' }, commission_payments: 1, attribution_days: 30, hold_days: 30,
  min_payout: '50', payout_methods: ['paypal', 'etransfer', 'wire'], trial_with_discount: false, self_signup: true, link_url: 'https://app.agentogami.com/?ref={code}' };
let program = { settings, defaults: settings, overrides: {} } as { settings: typeof settings; defaults: typeof settings; overrides: object };

/** Mocks everything the Studio shell and the billing screens call. Returns the state the test can change and inspect (`calls`). */
export async function host(page: Page, over: Partial<Host> = {}): Promise<Host> {
  program = { settings, defaults: settings, overrides: {} };
  const state: Host = { signedIn: true, billing: true, operator: false, google: true, status: statusOf(), campaign: true, referral: null, affiliate: null, payoutDetails: {},
    homeRun: { status: 202 }, requireSubscription: false, packCheckoutFails: false, checkoutUrl: '', calls: [], payouts: [], dueRows: [{ affiliate_id: 'aff1', name: 'Jane Creator', email: 'jane@example.com', code: 'jane', status: 'active',
      amount: 4500, amount_display: '45.00', currency: 'usd', commissions: 3, payout_method: 'paypal', payout_details: { email: 'jane.pay@example.com' } }], ...over };
  program = { settings, defaults: settings, overrides: {} };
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
      if (state.homeRun.status === 402) return route.fulfill({ status: 402, json: refusalBody(state.homeRun.shape ?? 'detail', state.homeRun.code ?? '', state.homeRun.message) });
      return route.fulfill({ status: 202, json: { run_id: 'run_1' } });
    }
    if (path === '/api/inbox') return route.fulfill({ json: { approvals: [], questions: [], count: 0 } });
    if (path === '/api/feedback/settings') return route.fulfill({ json: { deployment: true, effective: true } });
    return route.fulfill({ status: 404, json: { detail: 'Not Found' } });
  });
  // the stand-in for Stripe's page: whatever address the mock hands back for checkout or the portal
  await page.route('**/__stripe/**', route => route.fulfill({ contentType: 'text/html', body: '<!doctype html><title>Stripe</title><h1>Stripe test page</h1>' }));
  return state;
}
