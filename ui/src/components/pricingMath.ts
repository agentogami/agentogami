import type { Catalog, CreditPack, Interval, PlanInfo } from '../api/billingClient';

// every price comparison on /pricing, in the settings buy panel and in the out-of-credits dialog comes from here, computed from the
// catalog the page already loaded (never typed into a component). Prices arrive as whole-dollar strings ("49", "30.00"), so Number() is exact
// enough; the one place rounding matters is the saving claim, and that is always rounded DOWN so it is true against every pack.
const EPS = 1e-9;
const toNumber = (value: string | number | null | undefined): number | null => {
  if (value === null || value === undefined || value === '') return null;
  const number = typeof value === 'number' ? value : Number(value);
  return Number.isFinite(number) && number >= 0 ? number : null;
};
export const monthsIn = (interval: Interval): number => (interval === 'year' ? 12 : 1);

/** The price of 1,000 credits: price / credits * 1000, in cents rounded `round` ("1.09"), or null when it cannot be worked out. A pack's
 * price is rounded down and a plan's up, so the shown figures never make a plan look cheaper against a pack than it is. */
export function per1000(price: string | number | null | undefined, credits: number, round: 'down' | 'up' = 'down'): string | null {
  const amount = toNumber(price);
  if (amount === null || !(credits > 0)) return null;
  const cents = amount / credits * 1000 * 100;
  return ((round === 'up' ? Math.ceil(cents - EPS) : Math.floor(cents + EPS)) / 100).toFixed(2);
}

/** What 1,000 credits cost on a plan: the price of the period divided by the credits the period gives (allowance x months), rounded up. */
export function planPer1000(plan: PlanInfo, interval: Interval): string | null {
  return per1000(plan.prices[interval], plan.allowance * monthsIn(interval), 'up');
}

export const paidPlans = (plans: PlanInfo[]): PlanInfo[] => plans.filter(plan => plan.prices.month || plan.prices.year);

/** The pack with the lowest price per credit. */
export function cheapestPack(packs: CreditPack[]): CreditPack | null {
  let best: CreditPack | null = null;
  let bestUnit = Infinity;
  for (const pack of packs) {
    const price = toNumber(pack.price);
    if (price === null || !(pack.credits > 0)) continue;
    const unit = price / pack.credits;
    if (unit < bestUnit) { best = pack; bestUnit = unit; }
  }
  return best;
}

/** How much cheaper per credit a plan period is than the cheapest pack, as a whole percent rounded DOWN (0 when it is not cheaper). */
export function savingPercent(plan: PlanInfo, interval: Interval, packs: CreditPack[]): number {
  const pack = cheapestPack(packs);
  const price = toNumber(plan.prices[interval]);
  const packPrice = pack ? toNumber(pack.price) : null;
  if (!pack || price === null || packPrice === null || !(plan.allowance > 0) || !(packPrice > 0)) return 0;
  // 1 - (price / (allowance*months)) / (packPrice / packCredits), kept as one fraction.
  const planSide = price * pack.credits;
  const packSide = plan.allowance * monthsIn(interval) * packPrice;
  return Math.max(0, Math.floor((1 - planSide / packSide) * 100 + EPS));
}

/** The biggest saving any plan period has against the cheapest pack (0 when there is none). */
export function bestSavingPercent(catalog: Catalog): number {
  let best = 0;
  for (const plan of paidPlans(catalog.plans)) {
    for (const interval of ['month', 'year'] as const) best = Math.max(best, savingPercent(plan, interval, catalog.credits.packs));
  }
  return best;
}

/** The months a yearly price saves: 12 - year/month, rounded down. Returned only when every paid plan that has both prices agrees on it. */
export function monthsFree(plans: PlanInfo[]): number | null {
  let agreed: number | null = null;
  for (const plan of paidPlans(plans)) {
    const month = toNumber(plan.prices.month);
    const year = toNumber(plan.prices.year);
    if (month === null || year === null || month <= 0) return null;
    const free = Math.floor(12 - year / month + EPS);
    if (free <= 0 || (agreed !== null && agreed !== free)) return null;
    agreed = free;
  }
  return agreed;
}

/** `expire_after_days` as the words to say: months only for whole years (365 days = 12 months), otherwise the days, so it never rounds up;
 * null when the credits never expire. The site says it the same way (site/src/data/plans.ts `PACK_VALIDITY`). */
export function validity(days: number | null | undefined): { unit: 'months' | 'days'; n: number } | null {
  if (!days || days <= 0) return null;
  return days % 365 === 0 ? { unit: 'months', n: days / 365 * 12 } : { unit: 'days', n: days };
}
