import { billingRequest, type AffiliateRecord, type AffiliateStats, type CommissionRow, type Earnings, type Interval, type PayoutMethod, type PayoutRow } from './billingClient';

//  / spec B7, AFFILIATE_PROGRAM.md section 4: the admin console's Billing tabs are thin views over /api/billing/admin/*.
// A person who is not an operator gets 404 (the platform's convention), so the console's own operator check comes first.
// Payout details (bank information) are in `PayoutDue.payout_details` and `PayoutRow.details` and are shown only on the Payouts tab.

export type Summary = {
  enabled: boolean; referrals: { signups: number; customers: number }; commissions: Earnings; live_campaigns: string[];
};
export type Rates = Partial<Record<Interval, string | number | null>>;
export type ProgramSettings = {
  enabled: boolean; discount: Rates; commission: Rates; commission_payments: number; attribution_days: number; hold_days: number;
  min_payout: string | number; payout_methods: PayoutMethod[]; trial_with_discount: boolean; self_signup: boolean; link_url: string | null;
};
export type Program = { settings: ProgramSettings; defaults: ProgramSettings; overrides: Record<string, unknown> };
export type ProgramChange = Partial<Omit<ProgramSettings, 'link_url'>>;

export type CampaignRow = {
  id: string; name: string; description: string | null; discount: Rates; plans: string[] | null; starts_at: string; ends_at: string | null;
  active: boolean; redemptions: number; live: boolean;
};
export type CampaignInput = {
  name: string; discount: { month: string | null; year: string | null }; plans: string[] | null; starts_at?: string; ends_at: string | null; description: string | null;
};
export type CampaignChange = Partial<CampaignInput> & { active?: boolean };

export type AdminAffiliate = AffiliateRecord & {
  notes: string | null; terms: { discount?: Rates; commission?: Rates };
  /** Only on the detail read. */
  link?: string | null; stats?: AffiliateStats;
};
export type AffiliateInput = { name: string; email?: string; code?: string; account_id?: string; notes?: string };
export type AffiliateChange = { status?: AdminAffiliate['status']; notes?: string | null; terms?: { discount?: Rates; commission?: Rates } };

export type PayoutDue = {
  affiliate_id: string; name: string; email: string | null; code: string; status: string; amount: number; amount_display: string; currency: string;
  commissions: number; payout_method: PayoutMethod | null; payout_details: Record<string, string>;
};
export type PayoutDetail = PayoutRow & { commissions: CommissionRow[] };

const json = (method: string, body?: unknown): RequestInit => ({ method, ...(body === undefined ? {} : { body: JSON.stringify(body) }) });
const id = (value: string) => encodeURIComponent(value);
const query = (params: Record<string, string | undefined>) => {
  const search = new URLSearchParams(Object.entries(params).filter((pair): pair is [string, string] => Boolean(pair[1])));
  return [...search].length ? `?${search}` : '';
};

export const billingAdminClient = {
  summary: () => billingRequest<Summary>('/admin/summary'),
  program: () => billingRequest<Program>('/admin/program'),
  saveProgram: (change: ProgramChange) => billingRequest<Program>('/admin/program', json('PATCH', change)),
  resetProgram: () => billingRequest<Program>('/admin/program/reset', json('POST')),

  campaigns: () => billingRequest<CampaignRow[]>('/admin/campaigns'),
  createCampaign: (input: CampaignInput) => billingRequest<CampaignRow>('/admin/campaigns', json('POST', input)),
  changeCampaign: (campaign: string, change: CampaignChange) => billingRequest<CampaignRow>(`/admin/campaigns/${id(campaign)}`, json('PATCH', change)),

  affiliates: (filter: { q?: string; status?: string } = {}) => billingRequest<AdminAffiliate[]>(`/admin/affiliates${query(filter)}`),
  affiliate: (affiliate: string) => billingRequest<AdminAffiliate>(`/admin/affiliates/${id(affiliate)}`),
  createAffiliate: (input: AffiliateInput) => billingRequest<AdminAffiliate>('/admin/affiliates', json('POST', input)),
  changeAffiliate: (affiliate: string, change: AffiliateChange) => billingRequest<AdminAffiliate>(`/admin/affiliates/${id(affiliate)}`, json('PATCH', change)),
  adjust: (affiliate: string, amount: string, note: string) =>
    billingRequest<CommissionRow>(`/admin/affiliates/${id(affiliate)}/adjustments`, json('POST', { amount, note })),

  commissions: (filter: { affiliate_id?: string; status?: string } = {}) => billingRequest<CommissionRow[]>(`/admin/commissions${query(filter)}`),
  approve: (commission: string) => billingRequest<CommissionRow>(`/admin/commissions/${id(commission)}/approve`, json('POST')),
  reject: (commission: string, reason?: string) =>
    billingRequest<CommissionRow>(`/admin/commissions/${id(commission)}/reject`, json('POST', reason ? { reason } : {})),

  payoutsDue: () => billingRequest<PayoutDue[]>('/admin/payouts/due'),
  payouts: () => billingRequest<PayoutRow[]>('/admin/payouts'),
  payout: (payout: string) => billingRequest<PayoutDetail>(`/admin/payouts/${id(payout)}`),
  createPayout: (affiliate: string) => billingRequest<PayoutRow>('/admin/payouts', json('POST', { affiliate_id: affiliate })),
  markPaid: (payout: string, reference: string) => billingRequest<PayoutRow>(`/admin/payouts/${id(payout)}/paid`, json('POST', { reference })),
  cancelPayout: (payout: string) => billingRequest<PayoutRow>(`/admin/payouts/${id(payout)}/cancel`, json('POST', {})),
};
