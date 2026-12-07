import { useEffect, useRef, useState } from 'react';
import { useQuery } from '@tanstack/react-query';
import { Link, useSearchParams } from 'react-router-dom';
import { Check, CircleAlert, Coins, Tag, UserRound, Minus } from 'lucide-react';
import { billingClient, followBillingUrl, type CreditPack, type Interval, type Offers, type PlanInfo, type PriceRow } from '../api/billingClient';
import { readReferralCookie } from '../api/referral';
import { useApiAuthRevision } from '../hooks/useApiAuthRevision';
import { useAuth } from '../hooks/useAuth';
import { useBillingCatalog, useBillingStatus } from '../hooks/useBilling';
import { dateTime, money, percent, whole } from '../components/billingFormat';
import { useBillingErrorText } from '../components/billingErrors';
import { monthsFree, planPer1000, per1000, savingPercent, validity } from '../components/pricingMath';
import { TaxNote } from '../components/BillingParts';
import { openSignIn } from '../components/SignInNeeded';
import { Badge, Button, Card, EmptyState, ErrorState, IconTile, Loader, SegmentedControl } from '../components/ui/primitives';
import { useLanguage, useText } from '../i18n';
import './Billing.css';

//  / spec B7 + /pricing. The plans and packs are public (no sign-in to look). Subscribe -> POST /checkout {plan, interval, referral} ->
// the browser goes to Stripe. Signed out: the choice is kept in the address (?plan=&interval=) and in this tab, sign-in opens, and the
// checkout starts when the person is back and signed in.
const PENDING_KEY = 'agentogami:billing:pending-subscribe';
const PENDING_MS = 30 * 60_000;
type Pending = { plan: string; interval: Interval; at: number };
function savePending(plan: string, interval: Interval) {
  // The last choice wins: a plan chosen after a pack replaces it, and the other way round (savePendingPack).
  try { sessionStorage.removeItem(PENDING_PACK_KEY); sessionStorage.setItem(PENDING_KEY, JSON.stringify({ plan, interval, at: Date.now() } satisfies Pending)); } catch { /* the address still keeps the choice */ }
}
function takePending(): Pending | null {
  try {
    const raw = sessionStorage.getItem(PENDING_KEY);
    sessionStorage.removeItem(PENDING_KEY);
    const value = raw ? JSON.parse(raw) as Pending : null;
    return value && typeof value.plan === 'string' && (value.interval === 'month' || value.interval === 'year') && Date.now() - value.at < PENDING_MS ? value : null;
  } catch { return null; }
}
// One-time credits follow the same pattern: the choice is kept in this tab, and the checkout starts after sign-in, only for a pack the catalog has.
const PENDING_PACK_KEY = 'agentogami:billing:pending-pack';
type PendingPack = { pack: string; at: number };
function savePendingPack(pack: string) {
  try { sessionStorage.removeItem(PENDING_KEY); sessionStorage.setItem(PENDING_PACK_KEY, JSON.stringify({ pack, at: Date.now() } satisfies PendingPack)); } catch { /* sign-in still opens; the person presses Buy again */ }
}
function takePendingPack(): PendingPack | null {
  try {
    const raw = sessionStorage.getItem(PENDING_PACK_KEY);
    sessionStorage.removeItem(PENDING_PACK_KEY);
    const value = raw ? JSON.parse(raw) as PendingPack : null;
    return value && typeof value.pack === 'string' && Date.now() - value.at < PENDING_MS ? value : null;
  } catch { return null; }
}
export const isInterval = (value: string | null): value is Interval => value === 'month' || value === 'year';

/** the credits a plan gives once and never renews (Free only; `plans.free.features.free_once_credits` in billing.yaml), or 0. */
export const oneTimeCredits = (plan: PlanInfo | undefined | null): number => {
  const value = plan?.features.free_once_credits;
  return typeof value === 'number' && value > 0 ? value : 0;
};

/** What the plan includes, in the customer's words. */
export function PlanFeatures({ plan, unit }: { plan: PlanInfo; unit: string }) {
  const t = useText();
  const { language } = useLanguage();
  const live = typeof plan.features.live_agents === 'number' ? plan.features.live_agents : 0;
  const once = oneTimeCredits(plan);
  return <ul className="billing-features">
    <li><Check aria-hidden="true" strokeWidth={1.75} />{plan.allowance === 0 && once > 0 ? t('billing.feature.once', { n: whole(language, once), unit })
      : t('billing.feature.allowance', { n: whole(language, plan.allowance), unit })}</li>
    <li><Check aria-hidden="true" strokeWidth={1.75} />{live > 0 ? t('billing.feature.live', { n: live }) : t('billing.feature.noLive')}</li>
    {plan.features.developer_api === true && <li><Check aria-hidden="true" strokeWidth={1.75} />{t('billing.feature.api')}</li>}
    {plan.trial_days ? <li><Check aria-hidden="true" strokeWidth={1.75} />{t('billing.feature.trial', { n: plan.trial_days })}</li> : null}
  </ul>;
}

/** Under a plan's price: what 1,000 credits cost on it, and how much cheaper that is than the cheapest one-time pack (rounded down; shown only above 0). */
function PlanValue({ plan, interval, packs, currency, unit }: { plan: PlanInfo; interval: Interval; packs: CreditPack[]; currency: string; unit: string }) {
  const t = useText();
  const { language } = useLanguage();
  const unitPrice = planPer1000(plan, interval);
  const saving = savingPercent(plan, interval, packs);
  if (!unitPrice) return null;
  return <div className="billing-value">
    <span className="billing-meta nums">{t('billing.per1000', { price: money(language, unitPrice, currency), unit })}</span>
    {saving > 0 && <Badge tone="brand">{t('billing.plan.saving', { pct: percent(language, saving) })}</Badge>}
  </div>;
}

/** The monthly / yearly choice. The yearly label names the saving only when every paid plan agrees on it (computed from the plans, never typed). */
export function useIntervalOptions(plans: PlanInfo[]): { value: Interval; label: string }[] {
  const t = useText();
  const free = monthsFree(plans);
  const year = free === null ? t('billing.interval.year') : free === 1 ? t('billing.interval.yearSaving1') : t('billing.interval.yearSaving', { n: free });
  return [{ value: 'month', label: t('billing.interval.month') }, { value: 'year', label: year }];
}

/** "Valid for 12 months." / "Never expire", from the catalog's `expire_after_days`. */
export function useValidityText(days: number | null | undefined): string {
  const t = useText();
  const valid = validity(days);
  return !valid ? t('billing.packs.noExpire') : t(valid.unit === 'months' ? 'billing.packs.validMonths' : 'billing.packs.validDays', { n: valid.n });
}

export function Pricing() {
  const t = useText();
  const { language } = useLanguage();
  const revision = useApiAuthRevision();
  const auth = useAuth();
  const errorText = useBillingErrorText();
  const [params, setParams] = useSearchParams();
  const interval: Interval = isInterval(params.get('interval')) ? params.get('interval') as Interval : 'month';
  const catalog = useBillingCatalog();
  const code = readReferralCookie();
  const offers = useQuery<Offers>({ queryKey: ['billing', 'offers', revision, code, auth.signedIn], enabled: Boolean(catalog.data),
    queryFn: ({ signal }) => billingClient.offers(code, signal), retry: false, refetchOnWindowFocus: false });
  const status = useBillingStatus();
  const [busy, setBusy] = useState('');
  const [problem, setProblem] = useState('');
  const [packProblem, setPackProblem] = useState('');
  const starting = useRef(false);
  const validText = useValidityText(catalog.data?.credits.expire_after_days);
  const intervalOptions = useIntervalOptions(catalog.data?.plans ?? []);

  async function startCheckout(plan: string, chosen: Interval) {
    if (starting.current) return;
    starting.current = true; setBusy(plan); setProblem('');
    try {
      const link = await billingClient.checkout({ plan, interval: chosen, referral: readReferralCookie() });
      if (!followBillingUrl(link.url)) throw new Error('unusable address');
    } catch (failure) { setProblem(errorText(failure, 'billing.err.checkout')); setBusy(''); }
    finally { starting.current = false; }
  }
  async function startPack(pack: string) {
    if (starting.current) return;
    starting.current = true; setBusy(`pack:${pack}`); setPackProblem('');
    try {
      const link = await billingClient.creditsCheckout(pack);
      if (!followBillingUrl(link.url)) throw new Error('unusable address');
    } catch (failure) { setPackProblem(errorText(failure, 'billing.err.checkout')); setBusy(''); }
    finally { starting.current = false; }
  }
  function buyPack(pack: CreditPack) {
    if (!auth.signedIn) {
      savePendingPack(pack.key);
      setParams(current => { const next = new URLSearchParams(current); next.delete('plan'); return next; }, { replace: true });   // the period shown stays
      openSignIn();
      return;
    }
    void startPack(pack.key);
  }
  function subscribe(plan: PlanInfo) {
    if (!auth.signedIn) {
      // Sign-in first, keeping the choice: in the address (a Google sign-in comes back to it) and in this tab (a token sign-in stays here).
      savePending(plan.key, interval);
      setParams(current => { const next = new URLSearchParams(current); next.set('plan', plan.key); next.set('interval', interval); return next; }, { replace: true });
      openSignIn();
      return;
    }
    void startCheckout(plan.key, interval);
  }
  // Back from sign-in with a choice waiting: carry on to checkout once.
  const known = catalog.data?.plans;
  useEffect(() => {
    if (!auth.signedIn || !known) return;
    const pending = takePending();
    if (pending && known.some(plan => plan.key === pending.plan && plan.prices[pending.interval])) void startCheckout(pending.plan, pending.interval);
    // eslint-disable-next-line react-hooks/exhaustive-deps -- runs when the sign-in or the plans arrive, not on every render
  }, [auth.signedIn, known]);
  const knownPacks = catalog.data?.credits.packs;
  useEffect(() => {
    if (!auth.signedIn || !knownPacks) return;
    const pending = takePendingPack();
    if (pending && knownPacks.some(pack => pack.key === pending.pack)) void startPack(pending.pack);
    // eslint-disable-next-line react-hooks/exhaustive-deps -- runs when the sign-in or the packs arrive, not on every render
  }, [auth.signedIn, knownPacks]);

  if (catalog.isLoading) return <div className="billing-route"><Loader label={t('billing.loading')} /></div>;
  if (catalog.isError) return <div className="billing-route"><div className="billing-page"><ErrorState title={t('billing.pricing.errorTitle')} description={t('billing.pricing.errorBody')}>
    <Button onClick={() => void catalog.refetch()}>{t('billing.retry')}</Button></ErrorState></div></div>;
  const data = catalog.data;
  if (!data) return <div className="billing-route"><div className="billing-page"><EmptyState icon={Coins} title={t('billing.off.title')} description={t('billing.off.body')}>
    <Link className="ui-button ui-button--primary" to="/">{t('billing.off.home')}</Link></EmptyState></div></div>;

  const rows = offers.data?.prices ?? [];
  const rowFor = (plan: string): PriceRow | undefined => rows.find(row => row.plan === plan && row.interval === interval);
  const paid = data.plans.filter(plan => plan.prices.month || plan.prices.year);
  const free = data.plans.filter(plan => !plan.prices.month && !plan.prices.year);
  const subscription = status.data?.subscription;
  const currentKey = subscription?.entitled ? subscription.plan : null;
  const unit = data.unit;
  const packs = data.credits.packs;
  const entitled = Boolean(subscription?.entitled);
  const canBuy = !data.credits.require_subscription || entitled;      // the host decides; this only avoids offering a button that must fail
  const freePlan = data.plans.find(plan => plan.key === data.free_plan) ?? free[0];
  const freeLive = freePlan ? (typeof freePlan.features.live_agents === 'number' ? freePlan.features.live_agents : 0) : null;
  const packNote = data.credits.require_subscription
    ? [t('billing.packs.paidOnly'), validText]
    : [t('billing.packs.intro'), validText, t('billing.packs.usedAfter'), freeLive === 0 ? t('billing.packs.liveNeedsPlan') : ''];
  const referral = offers.data?.referral;
  const campaigns = offers.data?.campaigns ?? [];

  return <div className="billing-route"><div className="billing-page">
    <header><h1>{t('billing.pricing.title')}</h1><p>{t('billing.pricing.intro')}</p></header>
    {campaigns.map(campaign => <section key={campaign.id} className="billing-banner" aria-label={t('billing.campaign.label', { name: campaign.name })}>
      <IconTile icon={Tag} />
      <div><strong>{campaign.name}</strong>
        {campaign.description && <span>{campaign.description}</span>}
        <span>{campaign.ends_at ? t('billing.campaign.ends', { when: dateTime(language, campaign.ends_at) }) : t('billing.campaign.open')}</span></div>
    </section>)}
    {referral && <p className="billing-notice billing-notice--info"><UserRound aria-hidden="true" strokeWidth={1.75} />
      <span>{t('billing.referral.banner', { name: referral.affiliate })}</span></p>}
    {problem && <p role="alert" className="billing-notice billing-notice--error"><CircleAlert aria-hidden="true" strokeWidth={1.75} /><span>{problem}</span></p>}
    <div className="billing-toolbar">
      <SegmentedControl label={t('billing.interval.label')} value={interval} onChange={next => setParams(current => { const copy = new URLSearchParams(current); copy.set('interval', next); return copy; }, { replace: true })}
        options={intervalOptions} />
      <TaxNote />
    </div>
    <div className="billing-plans">
      {free.map(plan => <Card key={plan.key} className="billing-plan" aria-labelledby={`plan-${plan.key}`} data-current={!currentKey && auth.signedIn && status.data ? '' : undefined}>
        <header><h2 id={`plan-${plan.key}`}>{plan.name}</h2>{plan.description && <p>{plan.description}</p>}</header>
        <div className="billing-price"><div className="billing-price-line"><span className="billing-price-main">{money(language, 0, data.currency)}</span></div>
          <span className="billing-price-then">{t('billing.free.forever')}</span></div>
        <PlanFeatures plan={plan} unit={unit} />
        <footer>{!currentKey && auth.signedIn && status.data ? <Button disabled>{t('billing.plan.current')}</Button>
          : <Link className="ui-button" to="/">{t('billing.free.start')}</Link>}</footer>
      </Card>)}
      {paid.map(plan => {
        const base = plan.prices[interval];
        const row = rowFor(plan.key);
        const discounted = row && row.discount_percent ? row : undefined;
        const current = currentKey === plan.key && subscription?.interval === interval;
        const sameButOtherPeriod = currentKey === plan.key && !current;
        const per = t(interval === 'month' ? 'billing.per.month' : 'billing.per.year');
        return <Card key={plan.key} className="billing-plan" aria-labelledby={`plan-${plan.key}`} data-current={current ? '' : undefined}>
          <header><div className="billing-plan-title"><h2 id={`plan-${plan.key}`}>{plan.name}</h2>{current && <Badge tone="brand">{t('billing.plan.current')}</Badge>}</div>{plan.description && <p>{plan.description}</p>}</header>
          <div className="billing-price">
            {base === undefined ? <span className="billing-price-then">{t('billing.price.unavailable')}</span>
              : discounted ? <>
                <div className="billing-price-line">
                  <span className="billing-price-main">{money(language, discounted.first_payment, data.currency)}</span>
                  <span className="billing-price-per">{t('billing.price.firstPayment')}</span>
                </div>
                <div className="billing-price-line">
                  <s className="billing-price-was"><span className="billing-sr">{t('billing.price.regular')} </span>{money(language, discounted.price, data.currency)}</s>
                  <Badge tone="brand">{t('billing.price.off', { pct: percent(language, discounted.discount_percent) })}</Badge>
                </div>
                <span className="billing-price-then">{t('billing.price.then', { price: money(language, discounted.price, data.currency), per })}</span>
                {discounted.source === 'campaign' && discounted.campaign && <span className="billing-price-then">{t('billing.price.campaign', { name: discounted.campaign })}</span>}
              </> : <div className="billing-price-line">
                <span className="billing-price-main">{money(language, base, data.currency)}</span><span className="billing-price-per">{per}</span></div>}
          </div>
          {base !== undefined && <PlanValue plan={plan} interval={interval} packs={packs} currency={data.currency} unit={unit} />}
          <PlanFeatures plan={plan} unit={unit} />
          <footer>
            {current ? <Button disabled>{t('billing.plan.current')}</Button>
              : subscription?.entitled ? <Link className="ui-button" to={`/settings/billing?change=${encodeURIComponent(plan.key)}&interval=${interval}`}>{t(sameButOtherPeriod ? 'billing.plan.switchPeriod' : 'billing.plan.change')}</Link>
              : <Button variant="primary" disabled={base === undefined || busy !== ''} aria-busy={busy === plan.key || undefined} onClick={() => subscribe(plan)}>
                {busy === plan.key ? t('billing.plan.starting') : t('billing.plan.subscribe', { name: plan.name })}</Button>}
          </footer>
        </Card>;
      })}
    </div>
    {packs.length > 0 && <section className="billing-section" aria-labelledby="billing-packs">
      <h2 id="billing-packs">{t('billing.packs.title')}</h2>{/* the catalog's own name is English only: Studio's words, so Persian reads Persian */}
      <p className="billing-note">{packNote.filter(Boolean).join(' ')}</p>
      {packProblem && <p role="alert" className="billing-notice billing-notice--error"><CircleAlert aria-hidden="true" strokeWidth={1.75} /><span>{packProblem}</span></p>}
      <div className="billing-packs">{packs.map(pack => {
        const credits = t('billing.pack.credits', { n: whole(language, pack.credits), unit });
        const unitPrice = per1000(pack.price, pack.credits);
        const key = `pack:${pack.key}`;
        return <Card key={pack.key} className="billing-pack" aria-labelledby={`pack-${pack.key}`}>
          <h3 id={`pack-${pack.key}`} className="billing-pack-credits nums">{credits}</h3>
          <div className="billing-value">
            <span className="billing-price-main">{money(language, pack.price, data.currency)}</span>
            {unitPrice && <span className="billing-meta nums">{t('billing.per1000', { price: money(language, unitPrice, data.currency), unit })}</span>}
          </div>
          {canBuy && <footer><Button disabled={busy !== ''} aria-busy={busy === key || undefined} onClick={() => buyPack(pack)}>
            {busy === key ? t('billing.plan.starting') : t('billing.pack.buy', { what: credits })}</Button></footer>}
        </Card>;
      })}</div>
    </section>}
    {paid.length > 0 && packs.length > 0 && <section className="billing-section" aria-labelledby="billing-compare">
      <h2 id="billing-compare">{t('billing.compare.title')}</h2>
      <div className="billing-compare">
        <div>
          <h3>{t('billing.compare.plan.title')}</h3>
          <ul className="billing-features">
            <li><Check aria-hidden="true" strokeWidth={1.75} />{t('billing.compare.plan.price')}</li>
            <li><Check aria-hidden="true" strokeWidth={1.75} />{t('billing.compare.plan.renew')}</li>
            <li><Check aria-hidden="true" strokeWidth={1.75} />{t('billing.compare.plan.cancel')}</li>
          </ul>
        </div>
        <div>
          <h3>{t('billing.compare.once.title')}</h3>
          <ul className="billing-features">
            <li><Check aria-hidden="true" strokeWidth={1.75} />{data.credits.require_subscription ? t('billing.compare.once.needsPlan') : t('billing.compare.once.noSub')}</li>
            <li><Check aria-hidden="true" strokeWidth={1.75} />{validText}</li>
            <li className="billing-compare-minus"><Minus aria-hidden="true" strokeWidth={1.75} />{t('billing.compare.once.cost')}</li>
          </ul>
        </div>
      </div>
    </section>}
  </div></div>;
}
