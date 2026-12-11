import { requestJson } from './client';

// The operator's Overview (`GET /api/admin/overview?days=7|30`, hosts/admin_overview.py), hand-written like the other admin wires. Amounts
// are micro-units of `spend.currency` (1,000,000 = one unit). A figure the server could not give is null: the page draws a dash or hides it.
export type OverviewDays = 7 | 30;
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
  new: number; open_signup: number; active: number; near_cap: number; top: { account: string; spend: number }[];
};
export type AdminOverview = {
  window: { since: string; until: string; days: OverviewDays };
  now: OverviewNow; runs: OverviewRuns; spend: OverviewSpend; parts: OverviewPart[]; models: OverviewModel[]; accounts: OverviewAccounts;
};

export const overviewClient = {
  read: (days: OverviewDays, signal?: AbortSignal) => requestJson<AdminOverview>(`/api/admin/overview?days=${days}`, { signal }),
};
