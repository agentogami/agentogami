import { useState, type FormEvent } from 'react';
import { useQuery, useQueryClient } from '@tanstack/react-query';
import { Link } from 'react-router-dom';
import { CircleAlert, CircleCheck, Coins, Copy, Handshake } from 'lucide-react';
import { ApiFixError } from '../api/client';
import { affiliateClient, type AffiliateDashboard, type AffiliateRecord, type Catalog, type PayoutMethod } from '../api/billingClient';
import { useApiAuthRevision } from '../hooks/useApiAuthRevision';
import { useAuth } from '../hooks/useAuth';
import { useBillingCatalog } from '../hooks/useBilling';
import { useBillingErrorText } from '../components/billingErrors';
import { day, maskDetail, money, percent, whole } from '../components/billingFormat';
import { detailLabel, payoutFields, payoutMethodName } from '../components/payoutDetails';
import { isAuthFailure, SignInNeeded } from '../components/SignInNeeded';
import { Badge, Button, EmptyState, ErrorState, Field, Loader } from '../components/ui/primitives';
import { useLanguage, useText, type MessageKey } from '../i18n';
import './Billing.css';

//  / spec B7, AFFILIATE_PROGRAM.md section 5: /affiliate. "Become an affiliate" while GET /affiliate is 404, else the dashboard and the
// payout settings. Payout details are entered here and shown back masked; nowhere else in Studio except the admin's Payouts tab.
const notAffiliate = (error: unknown) => error instanceof ApiFixError && error.status === 404;

export function Affiliate() {
  const t = useText();
  const revision = useApiAuthRevision();
  const auth = useAuth();
  const catalog = useBillingCatalog();
  const dashboard = useQuery({ queryKey: ['billing', 'affiliate', revision], enabled: Boolean(catalog.data) && auth.signedIn,
    queryFn: ({ signal }) => affiliateClient.dashboard(signal), retry: false, refetchOnWindowFocus: false });
  let body;
  if (catalog.isLoading || !auth.loaded || (auth.signedIn && dashboard.isLoading)) body = <Loader label={t('billing.loading')} />;
  else if (!catalog.data) body = <EmptyState icon={Coins} title={t('billing.off.title')} description={t('billing.off.body')}>
    <Link className="ui-button ui-button--primary" to="/">{t('billing.off.home')}</Link></EmptyState>;
  else if (!auth.signedIn || (dashboard.isError && isAuthFailure(dashboard.error))) body = <SignInNeeded title={t('affiliate.signinTitle')} signedOut={t('affiliate.signin')} icon={Handshake} withSignIn />;
  else if (dashboard.isError && notAffiliate(dashboard.error)) body = <Apply onApplied={() => void dashboard.refetch()} />;
  else if (dashboard.isError) body = <ErrorState title={t('affiliate.errorTitle')} description={t('affiliate.errorBody')}><Button onClick={() => void dashboard.refetch()}>{t('billing.retry')}</Button></ErrorState>;
  else if (dashboard.data) body = <Dashboard data={dashboard.data} catalog={catalog.data} />;
  return <div className="billing-route"><div className="billing-page"><header><h1>{t('affiliate.title')}</h1></header>{body}</div></div>;
}

function Apply({ onApplied }: { onApplied: () => void }) {
  const t = useText();
  const errorText = useBillingErrorText();
  const [name, setName] = useState('');
  const [code, setCode] = useState('');
  const [busy, setBusy] = useState(false);
  const [problem, setProblem] = useState('');
  async function submit(event: FormEvent) {
    event.preventDefault();
    if (!name.trim() || busy) return;
    setBusy(true); setProblem('');
    try { await affiliateClient.apply({ name: name.trim(), ...(code.trim() ? { code: code.trim() } : {}) }); onApplied(); }
    catch (failure) { setProblem(errorText(failure, 'affiliate.apply.error')); setBusy(false); }
  }
  return <section className="billing-section" aria-labelledby="affiliate-apply">
    <h2 id="affiliate-apply">{t('affiliate.apply.title')}</h2>
    <p className="billing-note">{t('affiliate.apply.intro')}</p>
    <form className="billing-form" noValidate onSubmit={event => void submit(event)}>
      <Field label={t('affiliate.apply.name')} hint={t('affiliate.apply.nameHint')}>{(id, hint) =>
        <input id={id} aria-describedby={hint} autoComplete="name" value={name} onChange={event => { setName(event.target.value); setProblem(''); }} />}</Field>
      <Field label={t('affiliate.apply.code')} hint={t('affiliate.apply.codeHint')}>{(id, hint) =>
        <input id={id} aria-describedby={hint} dir="ltr" autoComplete="off" value={code} onChange={event => { setCode(event.target.value); setProblem(''); }} />}</Field>
      {problem && <p role="alert" className="billing-error">{problem}</p>}
      <div><Button type="submit" variant="primary" disabled={!name.trim() || busy} aria-busy={busy || undefined}>{busy ? t('affiliate.apply.busy') : t('affiliate.apply.submit')}</Button></div>
    </form>
  </section>;
}

const statusTone = { pending: 'warning', active: 'success', paused: 'warning', banned: 'danger' } as const;
const saleStatus = (status: string): MessageKey => ({ pending: 'affiliate.sale.pending', available: 'affiliate.sale.available', processing: 'affiliate.sale.processing',
  paid: 'affiliate.sale.paid', reversed: 'affiliate.sale.reversed' } as Record<string, MessageKey>)[status] ?? 'affiliate.sale.other';
const payoutStatus = (status: string): MessageKey => ({ pending: 'affiliate.payout.pending', paid: 'affiliate.payout.paid', canceled: 'affiliate.payout.canceled' } as Record<string, MessageKey>)[status] ?? 'affiliate.sale.other';

function Dashboard({ data, catalog }: { data: AffiliateDashboard; catalog: Catalog }) {
  const t = useText();
  const { language } = useLanguage();
  const [copied, setCopied] = useState(false);
  const me = data.affiliate;
  const link = data.link ?? `${window.location.origin}/?ref=${me.code}`;
  const e = data.stats.earnings;
  const planName = (key: string) => catalog.plans.find(plan => plan.key === key)?.name ?? key;
  async function copy() {
    try { await navigator.clipboard.writeText(link); setCopied(true); window.setTimeout(() => setCopied(false), 2500); } catch { setCopied(false); }
  }
  return <>
    <div className="billing-actions">
      <Badge tone={statusTone[me.status] ?? 'neutral'} mark={me.status !== 'active'}>{t(`affiliate.status.${me.status}` as MessageKey)}</Badge>
      <span className="billing-note">{t('affiliate.code', { code: me.code })}</span>
    </div>
    {me.status === 'pending' && <p className="billing-notice billing-notice--info"><CircleAlert aria-hidden="true" strokeWidth={1.75} /><span>{t('affiliate.pendingNote')}</span></p>}
    {(me.status === 'paused' || me.status === 'banned') && <p className="billing-notice billing-notice--warning"><CircleAlert aria-hidden="true" strokeWidth={1.75} /><span>{t(`affiliate.${me.status}Note` as MessageKey)}</span></p>}

    <section className="billing-section" aria-labelledby="affiliate-link">
      <h2 id="affiliate-link">{t('affiliate.link.title')}</h2>
      <div className="billing-link"><code>{link}</code>
        <Button onClick={() => void copy()}><Copy aria-hidden="true" strokeWidth={1.75} />{t('affiliate.link.copy')}</Button></div>
      <p role="status" className="billing-hint">{copied ? t('affiliate.link.copied') : ''}</p>
    </section>

    <section className="billing-section" aria-labelledby="affiliate-stats">
      <h2 id="affiliate-stats">{t('affiliate.stats.title')}</h2>
      <dl className="billing-stats">
        <div><dt>{t('affiliate.stats.clicks')}</dt><dd>{whole(language, data.stats.clicks)}</dd></div>
        <div><dt>{t('affiliate.stats.signups')}</dt><dd>{whole(language, data.stats.signups)}</dd></div>
        <div><dt>{t('affiliate.stats.customers')}</dt><dd>{whole(language, data.stats.customers)}</dd></div>
      </dl>
      <dl className="billing-stats">
        <div><dt>{t('affiliate.earn.pending')}</dt><dd>{money(language, e.pending_display, e.currency)}</dd></div>
        <div><dt>{t('affiliate.earn.available')}</dt><dd>{money(language, e.available_display, e.currency)}</dd></div>
        <div><dt>{t('affiliate.earn.processing')}</dt><dd>{money(language, e.processing_display, e.currency)}</dd></div>
        <div><dt>{t('affiliate.earn.paid')}</dt><dd>{money(language, e.paid_display, e.currency)}</dd></div>
      </dl>
    </section>

    <section className="billing-section" aria-labelledby="affiliate-rates">
      <h2 id="affiliate-rates">{t('affiliate.rates.title')}</h2>
      <p className="billing-note">{t('affiliate.rules', { attribution: data.program.attribution_days, hold: data.program.hold_days,
        min: money(language, data.program.min_payout, e.currency), n: data.program.commission_payments })}</p>
      <div className="ui-table-wrap"><table className="ui-table billing-table" aria-label={t('affiliate.rates.title')}>
        <thead><tr><th scope="col">{t('affiliate.rates.plan')}</th><th scope="col" className="num">{t('affiliate.rates.discount')}</th><th scope="col" className="num">{t('affiliate.rates.commission')}</th></tr></thead>
        <tbody>{data.program.terms.map(term => <tr key={`${term.plan}:${term.interval}`}>
          <td data-label={t('affiliate.rates.plan')}>{planName(term.plan)} · {t(term.interval === 'year' ? 'billing.badge.year' : 'billing.badge.month')}</td>
          <td data-label={t('affiliate.rates.discount')} className="num">{percent(language, term.customer_discount)}</td>
          <td data-label={t('affiliate.rates.commission')} className="num">{percent(language, term.commission)}</td></tr>)}</tbody>
      </table></div>
    </section>

    <section className="billing-section" aria-labelledby="affiliate-sales">
      <h2 id="affiliate-sales">{t('affiliate.sales.title')}</h2>
      {data.commissions.length === 0 ? <p className="billing-note">{t('affiliate.sales.empty')}</p>
        : <div className="ui-table-wrap"><table className="ui-table billing-table" aria-label={t('affiliate.sales.title')}>
          <thead><tr><th scope="col">{t('affiliate.col.date')}</th><th scope="col">{t('affiliate.col.plan')}</th><th scope="col" className="num">{t('affiliate.col.sale')}</th>
            <th scope="col" className="num">{t('affiliate.col.cut')}</th><th scope="col">{t('affiliate.col.status')}</th><th scope="col">{t('affiliate.col.customer')}</th></tr></thead>
          <tbody>{data.commissions.map(row => <tr key={row.id}>
            <td data-label={t('affiliate.col.date')}>{day(language, row.created_at)}</td>
            <td data-label={t('affiliate.col.plan')}>{row.plan ? planName(row.plan) : (row.note ?? '—')}</td>
            <td data-label={t('affiliate.col.sale')} className="num">{row.kind === 'sale' ? money(language, row.sale_amount_display, row.currency) : '—'}</td>
            <td data-label={t('affiliate.col.cut')} className="num">{money(language, row.amount_display, row.currency)}</td>
            <td data-label={t('affiliate.col.status')}>{t(saleStatus(row.status))}</td>
            <td data-label={t('affiliate.col.customer')} dir="ltr">{row.customer ?? '—'}</td></tr>)}</tbody>
        </table></div>}
    </section>

    <section className="billing-section" aria-labelledby="affiliate-payouts">
      <h2 id="affiliate-payouts">{t('affiliate.payouts.title')}</h2>
      {data.payouts.length === 0 ? <p className="billing-note">{t('affiliate.payouts.empty')}</p>
        : <div className="ui-table-wrap"><table className="ui-table billing-table" aria-label={t('affiliate.payouts.title')}>
          <thead><tr><th scope="col">{t('affiliate.col.date')}</th><th scope="col" className="num">{t('affiliate.col.amount')}</th><th scope="col">{t('affiliate.col.method')}</th>
            <th scope="col">{t('affiliate.col.status')}</th><th scope="col">{t('affiliate.col.reference')}</th></tr></thead>
          <tbody>{data.payouts.map(row => <tr key={row.id}>
            <td data-label={t('affiliate.col.date')}>{day(language, row.paid_at ?? row.created_at)}</td>
            <td data-label={t('affiliate.col.amount')} className="num">{money(language, row.amount_display, row.currency)}</td>
            <td data-label={t('affiliate.col.method')}>{row.method ? t(payoutMethodName[row.method]) : '—'}</td>
            <td data-label={t('affiliate.col.status')}>{t(payoutStatus(row.status))}</td>
            <td data-label={t('affiliate.col.reference')} dir="ltr">{row.reference ?? '—'}</td></tr>)}</tbody>
        </table></div>}
    </section>

    <PayoutSettings me={me} methods={data.program.payout_methods} />
  </>;
}

/** The affiliate's own payout method and details. What is saved comes back masked; to change it, enter the new details in full. */
function PayoutSettings({ me, methods }: { me: AffiliateRecord; methods: PayoutMethod[] }) {
  const t = useText();
  const client = useQueryClient();
  const errorText = useBillingErrorText();
  const saved = me.payout_method;
  const [editing, setEditing] = useState(!saved);
  const [method, setMethod] = useState<PayoutMethod>(saved ?? methods[0] ?? 'paypal');
  const [values, setValues] = useState<Record<string, string>>({});
  const [busy, setBusy] = useState(false);
  const [problem, setProblem] = useState('');
  const [done, setDone] = useState(false);
  const fields = payoutFields[method];
  const complete = fields.every(field => (values[field.key] ?? '').trim() !== '');
  async function submit(event: FormEvent) {
    event.preventDefault();
    if (!complete || busy) return;
    setBusy(true); setProblem(''); setDone(false);
    try {
      await affiliateClient.savePayout(method, Object.fromEntries(fields.map(field => [field.key, (values[field.key] ?? '').trim()])));
      setValues({}); setEditing(false); setDone(true);
      await client.invalidateQueries({ queryKey: ['billing', 'affiliate'] });
    } catch (failure) { setProblem(errorText(failure)); }
    finally { setBusy(false); }
  }
  return <section className="billing-section" aria-labelledby="affiliate-payout-settings">
    <h2 id="affiliate-payout-settings">{t('affiliate.settings.title')}</h2>
    <p className="billing-note">{t('affiliate.settings.intro')}</p>
    {done && <p role="status" className="billing-notice billing-notice--ok"><CircleCheck aria-hidden="true" strokeWidth={1.75} /><span>{t('affiliate.settings.saved')}</span></p>}
    {saved && !editing && <div className="billing-saved">
      <p><strong>{t(payoutMethodName[saved])}</strong></p>
      <dl>{Object.entries(me.payout_details).map(([key, value]) => <div key={key}>
        <dt>{detailLabel(key) ? t(detailLabel(key) as MessageKey) : key}</dt><dd dir="ltr">{maskDetail(String(value))}</dd></div>)}</dl>
      <div><Button onClick={() => { setEditing(true); setDone(false); setMethod(saved); }}>{t('affiliate.settings.change')}</Button></div>
    </div>}
    {editing && <form className="billing-form" noValidate onSubmit={event => void submit(event)}>
      <Field label={t('affiliate.settings.method')}>{id => <select id={id} value={method} onChange={event => { setMethod(event.target.value as PayoutMethod); setValues({}); }}>
        {methods.map(item => <option key={item} value={item}>{t(payoutMethodName[item])}</option>)}</select>}</Field>
      <div className="billing-form-row">{fields.map(field => <Field key={field.key} label={t(field.label)}>{id =>
        <input id={id} type={field.type} dir="ltr" autoComplete="off" value={values[field.key] ?? ''}
          onChange={event => { setValues(current => ({ ...current, [field.key]: event.target.value })); setProblem(''); }} />}</Field>)}</div>
      <p className="billing-hint">{t(method === 'wire' ? 'affiliate.settings.wireHint' : 'affiliate.settings.emailHint')}</p>
      {problem && <p role="alert" className="billing-error">{problem}</p>}
      <div className="billing-actions">
        <Button type="submit" variant="primary" disabled={!complete || busy} aria-busy={busy || undefined}>{busy ? t('ui.working') : t('affiliate.settings.save')}</Button>
        {saved && <Button disabled={busy} onClick={() => { setEditing(false); setValues({}); setProblem(''); }}>{t('billing.back')}</Button>}
      </div>
    </form>}
  </section>;
}
