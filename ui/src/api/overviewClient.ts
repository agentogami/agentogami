import { useQuery } from '@tanstack/react-query';
import { requestJson } from './client';
import { useOperatorAccess } from './operatorClient';
import { useApiAuthRevision } from '../hooks/useApiAuthRevision';

// The operator's Overview (`GET /api/admin/overview?days=7|30`, hosts/admin_overview.py), hand-written like the other admin wires. Amounts
// are micro-units of `spend.currency` (1,000,000 = one unit). A figure the server could not give is null: the page draws a dash or hides it.
export type OverviewDays = 7 | 30;
/** Live agents against how many the deployer can serve in all. `warning` from 80% (the money warning's mark), `reached` when every slot
 *  is taken; `off`: either number is unknown (no deployer, an older one), so slots and percent are null. */
export type LiveCapacity = { live: number | null; slots: number | null; percent: number | null; state: 'off' | 'normal' | 'warning' | 'reached' };
/** Today's (UTC) spend against the platform-wide daily limit, from the budget brake's own row: settled plus held. Percent is a whole number
 *  that is not capped at 100. `off`: the deployment has no platform limit, so limit and percent are null. */
export type SpendToday = { currency: string | null; spent: number; limit: number | null; percent: number | null; state: 'off' | 'normal' | 'warning' | 'reached';
  /** In the marks' read (`/api/admin/spend-today`) only: the deployer's room beside the money. */
  live_capacity?: LiveCapacity };
export type OverviewNow = {
  healthy: boolean; version: string; contracts_version: string;
  google_signin: boolean; web_search: boolean; knowledge_embeddings: boolean;
  /** How many provider keys are missing; null until the provider keys page exists on this server. */
  keys_missing: number | null;
  deployer: 'up' | 'down' | 'none';
  live_agents: number | null;
  /** How many live agents the deployer can serve in all: the ports of its range, its subnet blocks, and the smaller of the two. */
  capacity: { ports: number; blocks: number; slots: number } | null;
  runs_in_flight: number; failed_24h: number;
  /** Read on every request, never from the server's one-minute cache. */
  spend_today: SpendToday;
  live_capacity?: LiveCapacity;
};
export type OverviewRuns = {
  total: number; failed: number; failed_24h: number; limited: number; limited_24h: number;
  failed_by_reason: Record<string, number>; limited_by_reason: Record<string, number>; in_flight: number;
};
export type OverviewDay = { day: string; cost: number; by_model: { model: string | null; cost: number }[] };
export type OverviewSpend = {
  currency: string | null; other_currencies: string[]; total: number; daily: OverviewDay[];
  input_tokens: number; cache_read_tokens: number; cache_read_share: number | null;
};
export type Spread = { p50: number | null; p95: number | null };
export type OverviewModel = { model: string; calls: number; failed: number; fallback: number; first_word_ms: Spread; total_ms: Spread };
export type OverviewPart = { category: 'brain_eval' | 'agent_llm' | 'embedding' | 'rerank' | 'tool'; attempts: number; tokens: number };
export type OverviewAccounts = {
  new: number; open_signup: number; active: number; near_cap: number;
  /** Accounts the brake has stopped at their own daily limit today. */
  stopped: number;
  /** Unpaid accounts that spent today: how many, and settled plus held in micro-units. */
  unpaid: { active: number; spent: number };
  top: { account: string; spend: number }[];
};
export type AdminOverview = {
  window: { since: string; until: string; days: OverviewDays };
  now: OverviewNow; runs: OverviewRuns; spend: OverviewSpend; parts: OverviewPart[]; models: OverviewModel[]; accounts: OverviewAccounts;
};

export const overviewClient = {
  read: (days: OverviewDays, signal?: AbortSignal) => requestJson<AdminOverview>(`/api/admin/overview?days=${days}`, { signal }),
  today: (signal?: AbortSignal) => requestJson<SpendToday>('/api/admin/spend-today', { signal }),
};

/** Whether the platform's day needs the operator's attention: the shell's marks and the banners show for these two states. */
export const spendNeedsAttention = (today: SpendToday | undefined): today is SpendToday => today?.state === 'warning' || today?.state === 'reached';

/** The platform's day for the operator's marks (account menu, Overview link, Inbox): one small read every minute, only once the person is
 *  known to be an operator, so nobody else asks for it. */
export function useSpendToday() {
  const revision = useApiAuthRevision();
  const access = useOperatorAccess();
  return useQuery({ queryKey: ['admin-spend-today', revision], enabled: Boolean(access.data) && !access.isError,
    queryFn: ({ signal }) => overviewClient.today(signal), retry: false, refetchOnWindowFocus: false, refetchInterval: 60_000 });
}
