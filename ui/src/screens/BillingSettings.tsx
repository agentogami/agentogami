import { useEffect, useRef, useState } from 'react';
import { useQuery, useQueryClient } from '@tanstack/react-query';
import { Link, useSearchParams } from 'react-router-dom';
import { CircleAlert, CircleCheck, Coins, CreditCard, Info } from 'lucide-react';
import { billingClient, followBillingUrl, type AccountStatus, type Catalog, type Interval, type PlanInfo } from '../api/billingClient';
import { useAuth } from '../hooks/useAuth';
import { useBillingCatalog, useBillingStatus } from '../hooks/useBilling';
import { BillingConfirm, BillingMeter, TaxNote } from '../components/BillingParts';
import { useBillingErrorText } from '../components/billingErrors';
import { dateTime, money, whole } from '../components/billingFormat';
import { isAuthFailure, SignInNeeded } from '../components/SignInNeeded';
import { Badge, Button, Card, EmptyState, ErrorState, Loader, SegmentedControl } from '../components/ui/primitives';
import { useLanguage, useText } from '../i18n';
import { isInterval, oneTimeCredits, useIntervalOptions, useValidityText } from './Pricing';
import { per1000 } from '../components/pricingMath';
import './Billing.css';

//  / spec B7: /settings/billing. Plan, the monthly allowance, one-time credits and the reset date; Change plan, Buy credits, Manage billing
// (the Stripe portal), Cancel and Resume with the confirmation in the page. The host decides every rule; the disabled controls here only
// save a round trip and say why.
type Panel = 'none' | 'change' | 'buy' | 'cancel';
type Notice = { kind: 'ok' | 'error' | 'info'; text: string };
const noticeIcon = { ok: CircleCheck, error: CircleAlert, info: Info } as const;

export function BillingSettings() {
  const t = useText();
  const auth = useAuth();
  const catalog = useBillingCatalog();
  const status = useBillingStatus();
  if (catalog.isLoading || !auth.loaded) return <Shell><Loader label={t('billing.loading')} /></Shell>;
  if (catalog.isError) return <Shell><ErrorState title={t('billing.settings.errorTitle')} description={t('billing.settings.errorBody')}>
    <Button onClick={() => void catalog.refetch()}>{t('billing.retry')}</Button></ErrorState></Shell>;
  if (!catalog.data) return <Shell><EmptyState icon={Coins} title={t('billing.off.title')} description={t('billing.off.body')}>
    <Link className="ui-button ui-button--primary" to="/">{t('billing.off.home')}</Link></EmptyState></Shell>;
  if (!auth.signedIn || (status.isError && isAuthFailure(status.error))) return <Shell>
    <SignInNeeded title={t('billing.settings.signinTitle')} signedOut={t('billing.settings.signin')} icon={CreditCard} withSignIn /></Shell>;
  if (status.isError) return <Shell><ErrorState title={t('billing.settings.errorTitle')} description={t('billing.settings.errorBody')}>
    <Button onClick={() => void status.refetch()}>{t('billing.retry')}</Button></ErrorState></Shell>;
  if (!status.data) return <Shell><Loader label={t('billing.loading')} /></Shell>;
  return <Shell><Account catalog={catalog.data} account={status.data} /></Shell>;
}

function Shell({ children }: { children: React.ReactNode }) {
  const t = useText();
  return <div className="billing-route"><div className="billing-page">
    <header><h1>{t('billing.settings.title')}</h1><p>{t('billing.settings.intro')}</p></header>{children}</div></div>;
}

function Account({ catalog, account }: { catalog: Catalog; account: AccountStatus }) {
  const t = useText();
  const { language } = useLanguage();
  const client = useQueryClient();
  const errorText = useBillingErrorText();
  const [params] = useSearchParams();
  const [panel, setPanel] = useState<Panel>(() => params.get('buy') ? 'buy' : params.get('change') ? 'change' : 'none');
  const [notice, setNotice] = useState<Notice | null>(null);
  const [busy, setBusy] = useState('');
  const noticeRef = useRef<HTMLParagraphElement>(null);
  useEffect(() => { if (notice) noticeRef.current?.focus(); }, [notice]);

  const sub = account.subscription;
  const entitled = Boolean(sub?.entitled);
  const free = catalog.plans.find(plan => plan.key === catalog.free_plan);
  const planName = account.plan?.name ?? free?.name ?? t('billing.plan.free');
  const allowance = account.allowance;
  const freeOnce = entitled ? 0 : oneTimeCredits(free);   // a Free account's credits are given once, not renewed
  const used = allowance.total > 0 ? (allowance.used / allowance.total) * 100 : 0;
  // a Free account has no allowance; its notice follows the one-time credits it was given (what is left is `credits`: once under the
  // grant, the bought packs are spent first and are gone, so `credits` is the grant's own remainder).
  const noticeUsed = freeOnce > 0 ? Math.min(100, Math.max(0, ((freeOnce - account.credits) / freeOnce) * 100)) : used;
  const unit = account.unit;
  const packsNeedPlan = catalog.credits.require_subscription && !entitled;
  const past = sub?.status === 'past_due' || sub?.status === 'unpaid';
  const refresh = () => client.invalidateQueries({ queryKey: ['billing', 'status'] });

  async function run(name: string, action: () => Promise<void>) {
    if (busy) return;
    setBusy(name); setNotice(null);
    try { await action(); } catch (failure) { setNotice({ kind: 'error', text: errorText(failure) }); }
    finally { setBusy(''); }
  }
  const portal = () => run('portal', async () => {
    const link = await billingClient.portal();
    if (!followBillingUrl(link.url)) throw new Error('unusable address');
  });
  const resume = () => run('resume', async () => {
    await billingClient.resume(); await refresh();
    setNotice({ kind: 'ok', text: t('billing.resumed', { plan: planName }) });
  });
  const keepPlan = () => run('keep', async () => {
    await billingClient.cancelPendingChange(); await refresh();
    setNotice({ kind: 'ok', text: t('billing.pending.kept', { plan: planName }) });
  });

  return <>
    <div aria-live="polite">
      {notice && (() => { const Icon = noticeIcon[notice.kind]; return <p ref={noticeRef} tabIndex={-1} role={notice.kind === 'error' ? 'alert' : 'status'}
        className={`billing-notice billing-notice--${notice.kind === 'info' ? 'info' : notice.kind}`}><Icon aria-hidden="true" strokeWidth={1.75} /><span>{notice.text}</span></p>; })()}
    </div>
    {noticeUsed >= 80 && !past && <p role="status" data-testid="usage-notice" className="billing-notice billing-notice--warning"><CircleAlert aria-hidden="true" strokeWidth={1.75} />
      <span>{freeOnce > 0 ? (noticeUsed >= 100 ? t('billing.usage.freeNotice100') : t('billing.usage.freeNotice80', { pct: whole(language, Math.floor(noticeUsed)) }))
        : noticeUsed >= 100 ? t('billing.usage.notice100') : t('billing.usage.notice80', { pct: whole(language, Math.floor(noticeUsed)) })}</span>
      {packsNeedPlan ? <Link className="ui-button" to="/pricing">{t('billing.upgrade')}</Link>
        : <Button onClick={() => setPanel('buy')}>{t('billing.buy')}</Button>}</p>}
    {past && <p role="alert" className="billing-notice billing-notice--warning"><CircleAlert aria-hidden="true" strokeWidth={1.75} /><span>{t('billing.pastDue')}</span>
      <Button onClick={() => void portal()}>{t('billing.portal')}</Button></p>}
    {sub?.pending_change && <p className="billing-notice billing-notice--info"><Info aria-hidden="true" strokeWidth={1.75} />
      <span>{t('billing.pending', { plan: catalog.plans.find(plan => plan.key === sub.pending_change?.plan)?.name ?? sub.pending_change.plan ?? t('billing.plan.free'),
        when: dateTime(language, sub.pending_change.effective_at) })}</span>
      <Button disabled={busy !== ''} onClick={() => void keepPlan()}>{t('billing.pending.keep')}</Button></p>}

    <div className="billing-grid">
      <Card className="billing-card" aria-labelledby="billing-plan-title">
        <h2 id="billing-plan-title">{t('billing.card.plan')}</h2>
        <p className="billing-figure">{planName}</p>
        <div className="billing-actions">
          {sub?.status === 'trialing' && <Badge tone="brand">{t('billing.badge.trial')}</Badge>}
          {past && <Badge tone="danger" mark>{t('billing.badge.pastDue')}</Badge>}
          {sub?.cancel_at_period_end && <Badge tone="warning" mark>{t('billing.badge.ends', { date: dateTime(language, sub.current_period_end) })}</Badge>}
          {sub?.interval && <Badge>{t(sub.interval === 'year' ? 'billing.badge.year' : 'billing.badge.month')}</Badge>}
        </div>
        {sub && !sub.cancel_at_period_end && sub.current_period_end && <p className="billing-note">{t('billing.renews', { date: dateTime(language, sub.current_period_end) })}</p>}
        {!entitled && <p className="billing-note">{t('billing.free.note')}</p>}
      </Card>

      <Card className="billing-card" aria-labelledby="billing-allowance-title">
        <h2 id="billing-allowance-title">{t('billing.card.allowance')}</h2>
        <p className="billing-figure nums">{whole(language, allowance.remaining)} <small>{t('billing.allowance.of', { total: whole(language, allowance.total), unit })}</small></p>
        <BillingMeter share={used} high={used >= 90} />
        <p className="billing-note">{allowance.total > 0 && allowance.resets_at ? t('billing.allowance.resets', { date: dateTime(language, allowance.resets_at) }) : t('billing.allowance.noReset')}</p>
        {allowance.suspended && <p className="billing-hint">{t('billing.allowance.suspended')}</p>}
      </Card>

      <Card className="billing-card" aria-labelledby="billing-flex-title">
        <h2 id="billing-flex-title">{t('billing.card.flex')}</h2>
        <p className="billing-figure nums">{whole(language, account.credits)} <small>{unit}</small></p>
        <p className="billing-note">{freeOnce > 0 ? t('billing.flex.freeOnce', { n: whole(language, freeOnce) }) : t('billing.flex.note')}{account.next_credit_expiry ? ` ${t('billing.flex.expiry', { date: dateTime(language, account.next_credit_expiry) })}` : ''}</p>
      </Card>
    </div>

    <div className="billing-actions" role="group" aria-label={t('billing.actions')}>
      {entitled ? <Button variant="primary" aria-expanded={panel === 'change'} onClick={() => setPanel(panel === 'change' ? 'none' : 'change')}>{t('billing.change')}</Button>
        : <Link className="ui-button ui-button--primary" to="/pricing">{t('billing.upgrade')}</Link>}
      <Button disabled={packsNeedPlan} aria-expanded={panel === 'buy'} aria-describedby={packsNeedPlan ? 'billing-packs-reason' : undefined}
        onClick={() => setPanel(panel === 'buy' ? 'none' : 'buy')}>{t('billing.buy')}</Button>
      {sub && <Button disabled={busy !== ''} aria-busy={busy === 'portal' || undefined} onClick={() => void portal()}>{t('billing.portal')}</Button>}
      {sub?.cancel_at_period_end ? <Button disabled={busy !== ''} aria-busy={busy === 'resume' || undefined} onClick={() => void resume()}>{t('billing.resume')}</Button>
        : entitled && <Button variant="danger" aria-expanded={panel === 'cancel'} onClick={() => setPanel(panel === 'cancel' ? 'none' : 'cancel')}>{t('billing.cancel')}</Button>}
    </div>
    {packsNeedPlan && <p id="billing-packs-reason" className="billing-hint">{t('billing.packs.needsPlan')}</p>}

    {panel === 'change' && sub && <ChangePanel catalog={catalog} account={account} initialPlan={params.get('change')} initialInterval={params.get('interval')}
      onClose={() => setPanel('none')} onDone={text => { setPanel('none'); setNotice({ kind: 'ok', text }); void refresh(); }} />}
    {panel === 'buy' && !packsNeedPlan && <BuyPanel catalog={catalog} unit={unit} onClose={() => setPanel('none')} />}
    {panel === 'cancel' && sub && <CancelConfirm planName={planName} until={sub.current_period_end} onBack={() => setPanel('none')}
      onDone={text => { setPanel('none'); setNotice({ kind: 'ok', text }); void refresh(); }} />}

    <Usage />
  </>;
}

function perOf(t: ReturnType<typeof useText>, interval: Interval) { return t(interval === 'month' ? 'billing.per.month' : 'billing.per.year'); }

function ChangePanel({ catalog, account, initialPlan, initialInterval, onClose, onDone }: {
  catalog: Catalog; account: AccountStatus; initialPlan: string | null; initialInterval: string | null; onClose: () => void; onDone: (text: string) => void;
}) {
  const t = useText();
  const { language } = useLanguage();
  const errorText = useBillingErrorText();
  const sub = account.subscription;
  const paid = catalog.plans.filter(plan => plan.prices.month || plan.prices.year);
  const intervalOptions = useIntervalOptions(catalog.plans);
  const [interval, setInterval] = useState<Interval>(isInterval(initialInterval) ? initialInterval : sub?.interval ?? 'month');
  const [plan, setPlan] = useState<string>(initialPlan && paid.some(item => item.key === initialPlan) ? initialPlan : sub?.plan ?? paid[0]?.key ?? '');
  const [busy, setBusy] = useState(false);
  const [problem, setProblem] = useState('');
  const same = plan === sub?.plan && interval === sub?.interval;
  const chosen: PlanInfo | undefined = paid.find(item => item.key === plan);

  async function submit() {
    if (!chosen || busy) return;
    setBusy(true); setProblem('');
    try {
      const result = await billingClient.changePlan(chosen.key, interval);
      if (result.outcome === 'payment_required' && result.invoice_url) {
        if (!followBillingUrl(result.invoice_url)) throw new Error('unusable address');
        return;
      }
      onDone(result.outcome === 'scheduled' ? t('billing.change.scheduled', { plan: chosen.name, date: dateTime(language, result.effective_at) })
        : result.outcome === 'unchanged' ? t('billing.change.unchanged') : t('billing.change.applied', { plan: chosen.name }));
    } catch (failure) { setProblem(errorText(failure)); }
    finally { setBusy(false); }
  }
  return <section className="billing-panel" aria-label={t('billing.change.title')}>
    <h3>{t('billing.change.title')}</h3>
    <SegmentedControl label={t('billing.interval.label')} value={interval} onChange={setInterval} options={intervalOptions} />
    <fieldset><legend>{t('billing.change.pick')}</legend>
      {paid.map(item => {
        const price = item.prices[interval];
        return <label key={item.key} className="billing-choice">
          <input type="radio" name="change-plan" value={item.key} checked={plan === item.key} disabled={price === undefined} onChange={() => setPlan(item.key)} />
          <span><strong>{item.name}{item.key === sub?.plan && ` (${t('billing.plan.current').toLowerCase()})`}</strong>
            <small>{price === undefined ? t('billing.price.unavailable') : `${money(language, price, catalog.currency)} ${perOf(t, interval)} · ${t('billing.feature.allowance', { n: whole(language, item.allowance), unit: account.unit })}`}</small></span>
        </label>;
      })}
    </fieldset>
    <p className="billing-hint">{t('billing.change.hint')}</p>
    <TaxNote />
    {problem && <p role="alert" className="billing-error">{problem}</p>}
    <div className="billing-confirm-actions">
      <Button disabled={busy} onClick={onClose}>{t('billing.back')}</Button>
      <Button variant="primary" disabled={busy || same || !chosen} aria-busy={busy || undefined} onClick={() => void submit()}>
        {busy ? t('ui.working') : t('billing.change.confirm', { plan: chosen?.name ?? '' })}</Button>
    </div>
  </section>;
}

function BuyPanel({ catalog, unit, onClose }: { catalog: Catalog; unit: string; onClose: () => void }) {
  const t = useText();
  const { language } = useLanguage();
  const errorText = useBillingErrorText();
  const validText = useValidityText(catalog.credits.expire_after_days);
  const [pack, setPack] = useState(catalog.credits.packs[0]?.key ?? '');
  const [busy, setBusy] = useState(false);
  const [problem, setProblem] = useState('');
  async function submit() {
    if (!pack || busy) return;
    setBusy(true); setProblem('');
    try {
      const link = await billingClient.creditsCheckout(pack);
      if (!followBillingUrl(link.url)) throw new Error('unusable address');
    } catch (failure) { setProblem(errorText(failure, 'billing.err.checkout')); setBusy(false); }
  }
  return <section className="billing-panel" aria-label={t('billing.buy.title')}>
    <h3>{t('billing.buy.title')}</h3>
    <fieldset><legend>{t('billing.buy.pick')}</legend>
      {catalog.credits.packs.map(item => {
        const each = per1000(item.price, item.credits);
        return <label key={item.key} className="billing-choice">
          <input type="radio" name="buy-pack" value={item.key} checked={pack === item.key} onChange={() => setPack(item.key)} />
          <span><strong>{t('billing.pack.credits', { n: whole(language, item.credits), unit })}</strong>
            <small>{money(language, item.price, catalog.currency)}{each ? ` · ${t('billing.per1000', { price: money(language, each, catalog.currency), unit })}` : ''}</small></span>
        </label>;
      })}
    </fieldset>
    <p className="billing-hint">{validText}</p>
    <TaxNote />
    {problem && <p role="alert" className="billing-error">{problem}</p>}
    <div className="billing-confirm-actions">
      <Button disabled={busy} onClick={onClose}>{t('billing.back')}</Button>
      <Button variant="primary" disabled={busy || !pack} aria-busy={busy || undefined} onClick={() => void submit()}>{busy ? t('billing.plan.starting') : t('billing.buy.confirm')}</Button>
    </div>
  </section>;
}

function CancelConfirm({ planName, until, onBack, onDone }: { planName: string; until: string | null; onBack: () => void; onDone: (text: string) => void }) {
  const t = useText();
  const { language } = useLanguage();
  const errorText = useBillingErrorText();
  const [busy, setBusy] = useState(false);
  const [problem, setProblem] = useState('');
  async function cancel() {
    setBusy(true); setProblem('');
    try { await billingClient.cancel(); onDone(t('billing.cancel.done', { date: dateTime(language, until) })); }
    catch (failure) { setProblem(errorText(failure)); setBusy(false); }
  }
  return <BillingConfirm title={t('billing.cancel.title')} confirmLabel={t('billing.cancel.confirm')} busyLabel={t('billing.cancel.busy')} busy={busy} danger
    backLabel={t('billing.cancel.keep')} error={problem} onBack={onBack} onConfirm={() => void cancel()}>
    <p>{t('billing.cancel.body', { plan: planName, date: dateTime(language, until) })}</p>
  </BillingConfirm>;
}

function Usage() {
  const t = useText();
  const { language } = useLanguage();
  const usage = useQuery({ queryKey: ['billing', 'usage'], queryFn: ({ signal }) => billingClient.usage(10, signal), retry: false, refetchOnWindowFocus: false });
  return <section className="billing-section" aria-labelledby="billing-usage-title">
    <h2 id="billing-usage-title">{t('billing.usage.title')}</h2>
    {usage.isLoading ? <Loader label={t('billing.loading')} />
      : usage.isError ? <p className="billing-note">{t('billing.usage.error')}</p>
      : !usage.data?.length ? <p className="billing-note">{t('billing.usage.empty')}</p>
      : <div className="ui-table-wrap"><table className="ui-table billing-table" aria-label={t('billing.usage.title')}>
        <thead><tr><th scope="col">{t('billing.usage.when')}</th><th scope="col">{t('billing.usage.what')}</th><th scope="col" className="num">{t('billing.usage.credits')}</th></tr></thead>
        <tbody>{usage.data.map(row => <tr key={row.id}>
          <td data-label={t('billing.usage.when')}>{dateTime(language, row.created_at)}</td>
          <td data-label={t('billing.usage.what')}>{row.action ?? t('billing.usage.model')}</td>
          <td data-label={t('billing.usage.credits')} className="num">{whole(language, row.charged)}</td></tr>)}</tbody>
      </table></div>}
  </section>;
}
