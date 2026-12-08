import { useState, type FormEvent } from 'react';
import { useQuery, useQueryClient } from '@tanstack/react-query';
import { useNavigate } from 'react-router-dom';
import { CircleAlert, CircleCheck } from 'lucide-react';
import { billingAdminClient, type Program, type ProgramChange, type ProgramSettings } from '../api/billingAdminClient';
import type { PayoutMethod } from '../api/billingClient';
import { useApiAuthRevision } from '../hooks/useApiAuthRevision';
import { BillingConfirm } from '../components/BillingParts';
import { useBillingErrorText } from '../components/billingErrors';
import { money, whole } from '../components/billingFormat';
import { payoutMethodName } from '../components/payoutDetails';
import { Badge, Button, ErrorState, Field, Loader, Tabs } from '../components/ui/primitives';
import { useLanguage, useText, type MessageKey } from '../i18n';
import { AdminAffiliates, AdminCampaigns, AdminCommissions, AdminPayouts } from './AdminBillingGrowth';
import './Billing.css';
import './AdminBilling.css';

//  / spec B7, AFFILIATE_PROGRAM.md section 4: the console's Billing section. Six tabs, each a thin view over /api/billing/admin/*. Amounts
// are the host's `*_display` strings. Anything that moves money (Create payout, Mark paid) asks in the page first, never in a browser dialog.
export const adminBillingTabs = ['overview', 'settings', 'campaigns', 'affiliates', 'commissions', 'payouts'] as const;
export type AdminBillingTab = (typeof adminBillingTabs)[number];
export const isAdminBillingTab = (value: string | undefined): value is AdminBillingTab => (adminBillingTabs as readonly (string | undefined)[]).includes(value);

export function AdminBilling({ tab }: { tab: AdminBillingTab }) {
  const t = useText();
  const navigate = useNavigate();
  const content: Record<AdminBillingTab, () => React.ReactNode> = {
    overview: () => <Overview />, settings: () => <Settings />, campaigns: () => <AdminCampaigns />,
    affiliates: () => <AdminAffiliates />, commissions: () => <AdminCommissions />, payouts: () => <AdminPayouts />,
  };
  return <div className="admin-billing">
    <Tabs label={t('adminBilling.tabs')} value={tab} onChange={next => navigate(`/admin/billing/${next}`)}
      tabs={adminBillingTabs.map(value => ({ value, label: t(`adminBilling.tab.${value}` as MessageKey), content: value === tab ? content[value]() : null }))} />
  </div>;
}

function Overview() {
  const t = useText();
  const { language } = useLanguage();
  const revision = useApiAuthRevision();
  const summary = useQuery({ queryKey: ['billing-admin', 'summary', revision], queryFn: () => billingAdminClient.summary(), retry: false, refetchOnWindowFocus: false });
  if (summary.isLoading) return <Loader label={t('adminBilling.loading')} />;
  if (summary.isError || !summary.data) return <ErrorState title={t('adminBilling.errorTitle')} description={t('adminBilling.errorBody')}>
    <Button onClick={() => void summary.refetch()}>{t('billing.retry')}</Button></ErrorState>;
  const data = summary.data;
  const c = data.commissions;
  return <div className="admin-billing-stack">
    <section className="billing-section" aria-labelledby="ab-program">
      <h2 id="ab-program">{t('adminBilling.overview.program')}</h2>
      <p><Badge tone={data.enabled ? 'brand' : 'neutral'}>{t(data.enabled ? 'adminBilling.overview.on' : 'adminBilling.overview.off')}</Badge></p>
      <dl className="billing-stats">
        <div><dt>{t('adminBilling.overview.signups')}</dt><dd>{whole(language, data.referrals.signups)}</dd></div>
        <div><dt>{t('adminBilling.overview.customers')}</dt><dd>{whole(language, data.referrals.customers)}</dd></div>
      </dl>
    </section>
    <section className="billing-section" aria-labelledby="ab-commissions">
      <h2 id="ab-commissions">{t('adminBilling.overview.commissions')}</h2>
      <dl className="billing-stats">
        <div><dt>{t('adminBilling.overview.pending')}</dt><dd>{money(language, c.pending_display, c.currency)}</dd></div>
        <div><dt>{t('adminBilling.overview.available')}</dt><dd>{money(language, c.available_display, c.currency)}</dd></div>
        <div><dt>{t('adminBilling.overview.processing')}</dt><dd>{money(language, c.processing_display, c.currency)}</dd></div>
        <div><dt>{t('adminBilling.overview.paid')}</dt><dd>{money(language, c.paid_display, c.currency)}</dd></div>
      </dl>
    </section>
    <section className="billing-section" aria-labelledby="ab-live">
      <h2 id="ab-live">{t('adminBilling.overview.live')}</h2>
      {data.live_campaigns.length === 0 ? <p className="billing-note">{t('adminBilling.overview.noLive')}</p>
        : <ul className="admin-billing-list">{data.live_campaigns.map(name => <li key={name}><Badge tone="success" mark>{name}</Badge></li>)}</ul>}
    </section>
  </div>;
}

// ---- Settings ----------------------------------------------------------------------------------------------------------------
type Form = { enabled: boolean; dm: string; dy: string; cm: string; cy: string; payments: string; attribution: string; hold: string; min: string;
  methods: PayoutMethod[]; trial: boolean; self: boolean };
const text = (value: string | number | null | undefined) => (value === null || value === undefined ? '' : String(value));
const formOf = (s: ProgramSettings): Form => ({ enabled: s.enabled, dm: text(s.discount.month), dy: text(s.discount.year), cm: text(s.commission.month), cy: text(s.commission.year),
  payments: text(s.commission_payments), attribution: text(s.attribution_days), hold: text(s.hold_days), min: text(s.min_payout),
  methods: [...s.payout_methods], trial: s.trial_with_discount, self: s.self_signup });
const same = (a: string, b: string) => a === b || (a !== '' && b !== '' && Number(a) === Number(b));
const allMethods: PayoutMethod[] = ['paypal', 'etransfer', 'wire'];

/** Only what changed is sent (the host merges per field), so an untouched field is never rewritten. */
function changes(now: Form, was: Form): ProgramChange {
  const out: ProgramChange = {};
  if (now.enabled !== was.enabled) out.enabled = now.enabled;
  if (!same(now.dm, was.dm) || !same(now.dy, was.dy)) out.discount = { month: Number(now.dm), year: Number(now.dy) };
  if (!same(now.cm, was.cm) || !same(now.cy, was.cy)) out.commission = { month: Number(now.cm), year: Number(now.cy) };
  if (!same(now.payments, was.payments)) out.commission_payments = Number(now.payments);
  if (!same(now.attribution, was.attribution)) out.attribution_days = Number(now.attribution);
  if (!same(now.hold, was.hold)) out.hold_days = Number(now.hold);
  if (!same(now.min, was.min)) out.min_payout = Number(now.min);
  if (now.methods.join() !== was.methods.join()) out.payout_methods = now.methods;
  if (now.trial !== was.trial) out.trial_with_discount = now.trial;
  if (now.self !== was.self) out.self_signup = now.self;
  return out;
}

function Settings() {
  const t = useText();
  const revision = useApiAuthRevision();
  const program = useQuery({ queryKey: ['billing-admin', 'program', revision], queryFn: () => billingAdminClient.program(), retry: false, refetchOnWindowFocus: false });
  const [saved, setSaved] = useState('');   // here, not in the form: the form is redrawn from the host's answer after a save and would lose it
  if (program.isLoading) return <Loader label={t('adminBilling.loading')} />;
  if (program.isError || !program.data) return <ErrorState title={t('adminBilling.errorTitle')} description={t('adminBilling.errorBody')}>
    <Button onClick={() => void program.refetch()}>{t('billing.retry')}</Button></ErrorState>;
  // Keyed on what the host holds, so a saved or restored program redraws the form from the host's answer.
  return <ProgramForm key={JSON.stringify(program.data.settings)} program={program.data} saved={saved} setSaved={setSaved} />;
}

function ProgramForm({ program, saved, setSaved }: { program: Program; saved: string; setSaved: (text: string) => void }) {
  const t = useText();
  const client = useQueryClient();
  const revision = useApiAuthRevision();
  const errorText = useBillingErrorText();
  const original = formOf(program.settings);
  const [form, setForm] = useState<Form>(original);
  const [busy, setBusy] = useState(false);
  const [asking, setAsking] = useState(false);
  const [problem, setProblem] = useState('');
  const change = changes(form, original);
  const dirty = Object.keys(change).length > 0;
  const set = <K extends keyof Form>(key: K, value: Form[K]) => { setForm(current => ({ ...current, [key]: value })); setSaved(''); setProblem(''); };
  const keep = (next: Program, message: string) => { client.setQueryData(['billing-admin', 'program', revision], next); setSaved(message); };

  async function submit(event: FormEvent) {
    event.preventDefault();
    if (!dirty || busy) return;
    setBusy(true); setProblem(''); setSaved('');
    try { keep(await billingAdminClient.saveProgram(change), t('adminBilling.settings.saved')); }
    catch (failure) { setProblem(errorText(failure)); }
    finally { setBusy(false); }
  }
  async function restore() {
    setBusy(true); setProblem('');
    try { keep(await billingAdminClient.resetProgram(), t('adminBilling.settings.restored')); setAsking(false); }
    catch (failure) { setProblem(errorText(failure)); }
    finally { setBusy(false); }
  }
  const number = (key: keyof Form, label: MessageKey, hint: MessageKey, extra: { max?: number; step?: string } = {}) =>
    <Field label={t(label)} hint={t(hint)}>{(id, describedBy) =>
      <input id={id} type="number" inputMode="decimal" min={0} max={extra.max} step={extra.step ?? '1'} aria-describedby={describedBy} dir="ltr"
        value={form[key] as string} onChange={event => set(key, event.target.value as never)} />}</Field>;

  return <form className="admin-billing-form" noValidate onSubmit={event => void submit(event)}>
    <div aria-live="polite">
      {saved && <p role="status" className="billing-notice billing-notice--ok"><CircleCheck aria-hidden="true" strokeWidth={1.75} /><span>{saved}</span></p>}
      {problem && <p role="alert" className="billing-notice billing-notice--error"><CircleAlert aria-hidden="true" strokeWidth={1.75} /><span>{problem}</span></p>}
    </div>
    <label className="admin-billing-check"><input type="checkbox" checked={form.enabled} onChange={event => set('enabled', event.target.checked)} />
      <span><strong>{t('adminBilling.settings.enabled')}</strong><small>{t('adminBilling.settings.enabledHint')}</small></span></label>
    <fieldset className="admin-billing-fieldset"><legend>{t('adminBilling.settings.discount')}</legend>
      <div className="billing-form-row">
        {number('dm', 'adminBilling.settings.monthly', 'adminBilling.settings.discountHint', { max: 100, step: '0.01' })}
        {number('dy', 'adminBilling.settings.annual', 'adminBilling.settings.discountHintYear', { max: 100, step: '0.01' })}
      </div></fieldset>
    <fieldset className="admin-billing-fieldset"><legend>{t('adminBilling.settings.commission')}</legend>
      <div className="billing-form-row">
        {number('cm', 'adminBilling.settings.monthly', 'adminBilling.settings.commissionHint', { max: 100, step: '0.01' })}
        {number('cy', 'adminBilling.settings.annual', 'adminBilling.settings.commissionHintYear', { max: 100, step: '0.01' })}
      </div></fieldset>
    <div className="billing-form-row">
      {number('payments', 'adminBilling.settings.payments', 'adminBilling.settings.paymentsHint')}
      {number('attribution', 'adminBilling.settings.attribution', 'adminBilling.settings.attributionHint')}
      {number('hold', 'adminBilling.settings.hold', 'adminBilling.settings.holdHint')}
      {number('min', 'adminBilling.settings.min', 'adminBilling.settings.minHint', { step: '0.01' })}
    </div>
    <fieldset className="admin-billing-fieldset"><legend>{t('adminBilling.settings.methods')}</legend>
      {allMethods.map(method => <label key={method} className="admin-billing-check"><input type="checkbox" checked={form.methods.includes(method)}
        onChange={event => set('methods', allMethods.filter(item => item === method ? event.target.checked : form.methods.includes(item)))} />
        <span>{t(payoutMethodName[method])}</span></label>)}
      <p className="billing-hint">{t('adminBilling.settings.methodsHint')}</p></fieldset>
    <label className="admin-billing-check"><input type="checkbox" checked={form.trial} onChange={event => set('trial', event.target.checked)} />
      <span><strong>{t('adminBilling.settings.trial')}</strong><small>{t('adminBilling.settings.trialHint')}</small></span></label>
    <label className="admin-billing-check"><input type="checkbox" checked={form.self} onChange={event => set('self', event.target.checked)} />
      <span><strong>{t('adminBilling.settings.self')}</strong><small>{t('adminBilling.settings.selfHint')}</small></span></label>
    <div className="billing-actions">
      <Button type="submit" variant="primary" disabled={!dirty || busy || form.methods.length === 0} aria-busy={busy || undefined}>{busy ? t('ui.working') : t('adminBilling.settings.save')}</Button>
      <Button disabled={busy || asking} onClick={() => setAsking(true)}>{t('adminBilling.settings.restore')}</Button>
    </div>
    {asking && <BillingConfirm title={t('adminBilling.settings.restoreTitle')} confirmLabel={t('adminBilling.settings.restore')} busy={busy} onBack={() => setAsking(false)} onConfirm={() => void restore()}>
      <p>{t('adminBilling.settings.restoreBody')}</p></BillingConfirm>}
  </form>;
}
