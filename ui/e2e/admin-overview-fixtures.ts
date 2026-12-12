import type { AdminOverview, LiveCapacity, SpendToday } from '../src/api/overviewClient';

// The operator's Overview as the host answers it, with neutral invented numbers (public model names, made-up account ids), for the
// Overview specs and their screenshots. Amounts are micro-units of USD.
const usd = (value: number) => Math.round(value * 1_000_000);
// the 30 days end on 2026-12-10, the 7 days too
const day = (index: number) => new Date(Date.UTC(2026, 10, 11) + index * 86_400_000).toISOString().slice(0, 10);
const SPLIT: [string, number][] = [['gpt-4.1', 0.55], ['claude-sonnet-4', 0.3], ['gpt-4.1-mini', 0.1], ['text-embedding-3-small', 0.03]];
const WEEK = [3.1, 4.8, 6.2, 5.4, 9.6, 7.3, 4.8];   // 41.20 in all
const MONTH = [...[1.2, 2.4, 1.8, 2.9, 3.3, 2.1, 1.5, 2.2, 3.8, 4.1, 3.0, 2.6, 3.5, 4.4, 3.9, 5.0, 4.2, 3.6, 4.9, 5.3, 4.1, 3.7, 5.8], ...WEEK];

function days(costs: number[]): AdminOverview['spend']['daily'] {
  return costs.map((cost, index) => ({
    day: day(index + 30 - costs.length), cost: usd(cost),
    by_model: SPLIT.map(([model, share]) => ({ model, cost: usd(cost * share) })),
  }));
}

// Today's spend against a $50 platform daily limit, in the three states the page tells apart.
export type TodayState = 'normal' | 'warning' | 'reached';
const TODAY: Record<TodayState, number> = { normal: 4.8, warning: 42, reached: 50 };
export function spendToday(state: TodayState): SpendToday {
  const spent = usd(TODAY[state]), limit = usd(50);
  return { currency: 'USD', spent, limit, percent: Math.floor(spent * 100 / limit), state };
}

// The deployer's room: 4 of 40 (normal), 45 of 50 (90%: a warning) and 50 of 50 (every place taken).
export type RoomState = 'normal' | 'warning' | 'reached';
const ROOM: Record<RoomState, [number, number]> = { normal: [4, 40], warning: [45, 50], reached: [50, 50] };
export function liveCapacity(state: RoomState): LiveCapacity {
  const [live, slots] = ROOM[state];
  return { live, slots, percent: Math.floor(live * 100 / slots), state };
}

export function overviewFixture(window: 7 | 30 = 7, today: TodayState = 'normal', room: RoomState = 'normal'): AdminOverview {
  const costs = window === 7 ? WEEK : MONTH;
  const daily = days(costs);
  const total = daily.reduce((sum, item) => sum + item.cost, 0);
  const scale = window === 7 ? 1 : 3.4;
  const n = (value: number) => Math.round(value * scale);
  return {
    window: { since: `${daily[0].day}T00:00:00+00:00`, until: '2026-12-10T12:00:00+00:00', days: window },
    now: { healthy: true, version: 'a5db631c · 2026-12-09', contracts_version: '7.0.0', google_signin: true, web_search: false,
      knowledge_embeddings: true, keys_missing: null, deployer: 'up', live_agents: ROOM[room][0],
      capacity: { ports: ROOM[room][1], blocks: 2048, slots: ROOM[room][1] }, runs_in_flight: 2, failed_24h: 3, spend_today: spendToday(today),
      live_capacity: liveCapacity(room) },
    runs: { total: n(1_540), failed: n(22), failed_24h: 3, limited: n(14), limited_24h: 2, failed_by_reason: { provider_auth: n(12), unknown: n(4), SomethingNew: n(3), volatile_state_failed: n(3) },
      limited_by_reason: { active_time: n(9), budget: n(5) }, in_flight: 2 },
    spend: { currency: 'USD', other_currencies: [], total, daily, input_tokens: n(9_100_000), cache_read_tokens: n(5_730_000), cache_read_share: 0.63 },
    parts: [{ category: 'brain_eval', attempts: n(1_204), tokens: n(9_100_000) }, { category: 'agent_llm', attempts: n(310), tokens: n(800_000) },
      { category: 'embedding', attempts: n(122), tokens: n(200_000) }],
    models: [
      { model: 'gpt-4.1', calls: n(1_020), failed: n(4), fallback: n(11), first_word_ms: { p50: 1_200, p95: 3_900 }, total_ms: { p50: 8_000, p95: 31_000 } },
      { model: 'claude-sonnet-4', calls: n(214), failed: 0, fallback: 0, first_word_ms: { p50: 2_000, p95: 2_800 }, total_ms: { p50: 11_000, p95: 19_000 } },
      { model: 'gpt-4.1-mini', calls: n(96), failed: n(1), fallback: n(30), first_word_ms: { p50: 450, p95: 900 }, total_ms: { p50: 2_100, p95: 5_400 } },
    ],
    accounts: { new: n(12), open_signup: n(9), active: n(7), near_cap: 1, stopped: today === 'normal' ? 0 : 2,
      unpaid: { active: n(5), spent: usd(3.4 * scale) }, top: [
      { account: 'u-3f2a91c0b7d4e5f6', spend: usd(9.1 * scale) }, { account: 'u-77b0c4d2e18a9f35', spend: usd(6.4 * scale) },
      { account: 'u-c19e5a07d3b2f648', spend: usd(4.9 * scale) }, { account: 'u-0a5d83b6c7e1f294', spend: usd(2.2 * scale) }] },
  };
}
