import { ApiFixError, requestWithAuth } from './client';

//  / spec billing-credits-affiliates B6, B7: the customer side of billingkit's JSON routes, mounted at /api/billing. The shapes are
// billingkit 0.2.0's (contrib/fastapi.py, _async/growth_api.py, types.py), hand-written until a generated file includes them.
// Amounts that arrive as `*_display` strings are shown as they are (see components/billingFormat.ts); nothing here computes money.
// Errors: billingkit answers `{"error": "<code>", "message"}`; the platform's 402s answer `{"detail": {"code", "message", "upgrade_url"}}`.

export type Interval = 'month' | 'year';

export type PlanInfo = {
  key: string; name: string; rank: number; allowance: number;
  /** live_agents (number), developer_api, design_studio, test_runs, team_workspace (booleans) in agentogami's billing.yaml. */
  features: Record<string, number | boolean | string | null>;
  /** interval -> decimal amount as a string, e.g. {month: "49", year: "490"}; empty for the free plan. */
  prices: Partial<Record<Interval, string>>;
  trial_days: number | null; description: string | null;
};
export type CreditPack = { key: string; name: string; credits: number; price: string };
export type Catalog = {
  project: string; currency: string; unit: string; free_plan: string | null; plans: PlanInfo[];
  credits: { name: string; packs: CreditPack[]; expire_after_days: number | null; require_subscription: boolean };
};

export type PendingChange = { plan: string | null; interval: Interval | null; effective_at: string | null };
export type SubscriptionInfo = {
  id: string; status: string; plan: string | null; interval: Interval | null; current_period_end: string | null;
  cancel_at_period_end: boolean; trial_end: string | null; entitled: boolean; pending_change: PendingChange | null;
};
export type AllowanceInfo = {
  plan: string | null; total: number; used: number; remaining: number; window_start: string | null; resets_at: string | null; suspended: boolean;
};
export type AccountStatus = {
  account_id: string; plan: PlanInfo | null; subscription: SubscriptionInfo | null; allowance: AllowanceInfo;
  /** One-time credits (bought and promotional) that are left (once called Flex credits). */
  credits: number; held: number; available: number; unit: string; features: Record<string, number | boolean | string | null>;
  next_credit_expiry: string | null; trial_available: boolean;
};

export type OfferCampaign = {
  id: string; name: string; description: string | null; discount: Partial<Record<Interval, string | null>>; plans: string[] | null; ends_at: string | null;
};
export type PriceRow = {
  plan: string; interval: Interval; price: string; discount_percent: string | null; first_payment: string;
  source: 'campaign' | 'affiliate' | null; campaign?: string | null; ends_at?: string | null;
};
export type Offers = { campaigns: OfferCampaign[]; referral: { code: string; affiliate: string } | null; prices: PriceRow[] };

export type CheckoutLink = { url: string; session_id: string };
export type ChangeResult = {
  outcome: 'applied' | 'scheduled' | 'payment_required' | 'unchanged' | 'canceled' | 'resumed';
  plan: string | null; interval: Interval | null; effective_at: string | null; invoice_url: string | null;
};
export type UsageRow = { id: string; action: string | null; requested: number; charged: number; shortfall: number; created_at: string };
export type ClickResult = { valid: boolean; code?: string; affiliate?: string };
export type AttachResult = { attached: boolean; expires_at: string | null; status: string | null };

/** An error from the billing routes. `code` is the billing code (`insufficient_credits`, `already_subscribed`, `not_found`, ...); `status` is HTTP. */
export class BillingError extends ApiFixError {
  constructor(message: string, status: number, code: string | undefined, readonly upgradeUrl?: string) {
    super(message, status, undefined, code);
  }
}

function refusal(status: number, body: unknown): BillingError {
  const row = body && typeof body === 'object' ? body as Record<string, unknown> : {};
  const detail = row.detail && typeof row.detail === 'object' && !Array.isArray(row.detail) ? row.detail as Record<string, unknown> : null;
  const text = (value: unknown) => typeof value === 'string' && value ? value : undefined;
  const message = text(detail?.message) ?? text(row.message) ?? text(row.detail) ?? `HTTP ${status}`;
  const code = text(detail?.code) ?? text(row.error) ?? text(row.code);
  return new BillingError(message, status, code, text(detail?.upgrade_url) ?? text(row.upgrade_url));
}

/** One call to /api/billing<path>. The platform's session or token authenticates it (api/client.ts); a failure is a BillingError. */
export async function billingRequest<T>(path: string, init: RequestInit = {}): Promise<T> {
  const response = await requestWithAuth(`/api/billing${path}`, init);
  const body: unknown = await response.json().catch(() => undefined);
  if (!response.ok) throw refusal(response.status, body);
  if (body === undefined) throw new BillingError(`HTTP ${response.status}: the reply was not JSON`, response.status, undefined);
  return body as T;
}
const send = (method: string, body?: unknown, signal?: AbortSignal): RequestInit =>
  ({ method, signal, ...(body === undefined ? {} : { body: JSON.stringify(body) }) });

/** True when `value` looks like the public catalog. A host with billing off answers 404; anything else that is not a catalog is treated as off. */
const isCatalog = (value: unknown): value is Catalog => Boolean(value) && typeof value === 'object' && Array.isArray((value as Catalog).plans)
  && Boolean((value as Catalog).credits) && Array.isArray((value as Catalog).credits.packs);

// A host with billing off answers 404, and the browser logs every 404 as a red console error (the operator check had the same trouble, see
// operatorClient.ts). So that answer is remembered for ten minutes for the whole browser: a page load then asks nothing. Billing turned on
// later shows within those minutes (a new sign-in or a reload after them).
const OFF_KEY = 'agentogami:billing-off';
const OFF_MS = 10 * 60_000;
function knownOff(): boolean {
  try {
    const at = Number(localStorage.getItem(OFF_KEY));
    return Number.isFinite(at) && at > 0 && Date.now() - at >= 0 && Date.now() - at < OFF_MS;
  } catch { return false; }
}
function remember(off: boolean): void {
  try { if (off) localStorage.setItem(OFF_KEY, String(Date.now())); else localStorage.removeItem(OFF_KEY); } catch { /* asked again next time */ }
}

export const billingClient = {
  /** The public plans. `null` when billing is off on this host (404): every billing screen then stays hidden. */
  catalog: async (signal?: AbortSignal): Promise<Catalog | null> => {
    if (knownOff()) return null;
    try {
      const body = await billingRequest<unknown>('/plans', send('GET', undefined, signal));
      const found = isCatalog(body) ? body : null;
      remember(found === null);
      return found;
    } catch (failure) {
      if (failure instanceof ApiFixError && failure.status === 404) { remember(true); return null; }
      throw failure;
    }
  },
  status: (signal?: AbortSignal) => billingRequest<AccountStatus>('/status', send('GET', undefined, signal)),
  usage: (limit = 10, signal?: AbortSignal) => billingRequest<UsageRow[]>(`/usage?limit=${limit}`, send('GET', undefined, signal)),
  offers: (ref?: string | null, signal?: AbortSignal) =>
    billingRequest<Offers>(`/offers${ref ? `?ref=${encodeURIComponent(ref)}` : ''}`, send('GET', undefined, signal)),
  checkout: (body: { plan: string; interval: Interval; referral?: string | null }) =>
    billingRequest<CheckoutLink>('/checkout', send('POST', { plan: body.plan, interval: body.interval, ...(body.referral ? { referral: body.referral } : {}) })),
  confirm: (sessionId: string) => billingRequest<AccountStatus>('/checkout/confirm', send('POST', { session_id: sessionId })),
  creditsCheckout: (pack: string) => billingRequest<CheckoutLink>('/credits/checkout', send('POST', { pack })),
  portal: () => billingRequest<{ url: string }>('/portal', send('POST')),
  changePlan: (plan: string, interval?: Interval) =>
    billingRequest<ChangeResult>('/change-plan', send('POST', { plan, ...(interval ? { interval } : {}) })),
  cancel: () => billingRequest<ChangeResult>('/cancel', send('POST')),
  resume: () => billingRequest<ChangeResult>('/resume', send('POST')),
  cancelPendingChange: () => billingRequest<ChangeResult>('/cancel-pending-change', send('POST')),
  /** Counts a click on a `?ref=` link and says whether the code is good. No sign-in needed. */
  click: (code: string) => billingRequest<ClickResult>('/referrals/click', send('POST', { code })),
  /** Attaches the signed-in account to the affiliate. */
  attach: (code: string) => billingRequest<AttachResult>('/referrals', send('POST', { code })),
};

// ---- the affiliate's own dashboard (AFFILIATE_PROGRAM.md section 5) ---------------------------------------------------------
export type AffiliateStatus = 'pending' | 'active' | 'paused' | 'banned';
export type PayoutMethod = 'paypal' | 'etransfer' | 'wire';
export type AffiliateRecord = {
  id: string; code: string; name: string; email: string | null; account_id: string | null; status: AffiliateStatus;
  payout_method: PayoutMethod | null;
  /** The affiliate's own details, sent back to them. Shown masked (components/payoutDetails.ts); never logged. */
  payout_details: Record<string, string>;
  clicks: number; created_at: string;
};
export type Earnings = {
  currency: string; pending: number; available: number; processing: number; paid: number; lifetime: number;
  pending_display: string; available_display: string; processing_display: string; paid_display: string; lifetime_display: string;
};
export type AffiliateStats = { clicks: number; signups: number; customers: number; earnings: Earnings };
export type CommissionRow = {
  id: string; kind: 'sale' | 'clawback' | 'adjustment'; status: string; plan: string | null; interval: Interval | null;
  sale_amount: number; sale_amount_display: string; rate: string | null; amount: number; amount_display: string;
  reversed_amount: number; currency: string; customer: string | null; created_at: string; available_at: string; payout_id: string | null; note: string | null;
  /** Admin view only. */
  affiliate_id?: string;
};
export type PayoutRow = {
  id: string; affiliate_id: string; amount: number; amount_display: string; currency: string; status: 'pending' | 'paid' | 'canceled';
  method: PayoutMethod | null; reference: string | null; note: string | null; created_at: string; paid_at: string | null;
  /** Admin view only. */
  details?: Record<string, string>;
};
export type AffiliateTerm = { plan: string; interval: Interval; customer_discount: string; commission: string };
export type AffiliateDashboard = {
  affiliate: AffiliateRecord; link: string | null;
  program: { attribution_days: number; hold_days: number; min_payout: string; commission_payments: number; payout_methods: PayoutMethod[]; terms: AffiliateTerm[] };
  stats: AffiliateStats; commissions: CommissionRow[]; payouts: PayoutRow[];
};

export const affiliateClient = {
  /** 404 (`not_found`) means this account has no affiliate profile yet: the screen offers "Become an affiliate". */
  dashboard: (signal?: AbortSignal) => billingRequest<AffiliateDashboard>('/affiliate', send('GET', undefined, signal)),
  apply: (body: { name: string; code?: string }) => billingRequest<AffiliateRecord>('/affiliate/apply', send('POST', body)),
  savePayout: (method: PayoutMethod | null, details: Record<string, string>) =>
    billingRequest<AffiliateRecord>('/affiliate/payout', send('PUT', { method, details })),
};

/** Sends the browser to a Stripe page (checkout, portal, invoice). Only https addresses or this site's own are followed: a reply from the
 * host is trusted, but a stray `javascript:` or `data:` address is never navigated to. Returns false when it refused. */
export function followBillingUrl(url: unknown): boolean {
  if (typeof url !== 'string' || !url) return false;
  let target: URL;
  try { target = new URL(url, window.location.href); } catch { return false; }
  if (target.protocol !== 'https:' && target.origin !== window.location.origin) return false;
  window.location.assign(target.href);
  return true;
}
