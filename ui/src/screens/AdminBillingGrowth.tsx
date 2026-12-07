import { useState, type FormEvent, type ReactNode } from 'react';
import { useQuery, useQueryClient } from '@tanstack/react-query';
import { CircleAlert, CircleCheck } from 'lucide-react';
import { billingAdminClient, type AdminAffiliate, type CampaignRow, type PayoutDue } from '../api/billingAdminClient';
import type { CommissionRow, PayoutRow } from '../api/billingClient';
import { useApiAuthRevision } from '../hooks/useApiAuthRevision';
import { useBillingCatalog } from '../hooks/useBilling';
import { BillingConfirm } from '../components/BillingParts';
import { useBillingErrorText } from '../components/billingErrors';
import { dateTime, day, isoToLocalInput, localInputToIso, money, percent, whole } from '../components/billingFormat';
import { detailLabel, payoutMethodName } from '../components/payoutDetails';
import { Badge, Button, EmptyState, ErrorState, Field, Loader, SegmentedControl } from '../components/ui/primitives';
import { useLanguage, useText, type MessageKey } from '../i18n';
import './Billing.css';
import './AdminBilling.css';

//  / spec B7, AFFILIATE_PROGRAM.md section 4: Campaigns, Affiliates, Commissions and Payouts. Payout details (bank information) are drawn
// only in the Payouts tab, where the person sending the money needs them; no other tab reads or shows them.
type Note = { kind: 'ok' | 'error'; text: string } | null;
const useKey = (...parts: unknown[]) => [useApiAuthRevision(), ...parts];

function Notice({ note }: { note: Note }) {
  return <div aria-live="polite">{note && <p role={note.kind === 'error' ? 'alert' : 'status'} className={`billing-notice billing-notice--${note.kind}`}>
    {note.kind === 'ok' ? <CircleCheck aria-hidden="true" strokeWidth={1.75} /> : <CircleAlert aria-hidden="true" strokeWidth={1.75} />}<span>{note.text}</span></p>}</div>;
}
function Failed({ onRetry }: { onRetry: () => void }) {
  const t = useText();
  return <ErrorState title={t('adminBilling.errorTitle')} description={t('adminBilling.errorBody')}><Button onClick={onRetry}>{t('billing.retry')}</Button></ErrorState>;
}
const saleStatusKey = (status: string): MessageKey => ({ pending: 'affiliate.sale.pending', available: 'affiliate.sale.available', processing: 'affiliate.sale.processing',
  paid: 'affiliate.sale.paid', reversed: 'affiliate.sale.reversed' } as Record<string, MessageKey>)[status] ?? 'affiliate.sale.other';

// ---- Campaigns -----------------------------------------------------------------------------------------------------------------
type CampaignState = 'live' | 'scheduled' | 'ended' | 'off';
function stateOf(row: CampaignRow, now = Date.now()): CampaignState {
  if (row.live) return 'live';
  if (!row.active) return 'off';
  return new Date(row.starts_at).getTime() > now ? 'scheduled' : 'ended';
}
const stateTone = { live: 'success', scheduled: 'brand', ended: 'neutral', off: 'neutral' } as const;

export function AdminCampaigns() {
  const t = useText();
  const { language } = useLanguage();
  const client = useQueryClient();
  const errorText = useBillingErrorText();
  const key = useKey('campaigns');
  const list = useQuery({ queryKey: ['billing-admin', ...key], queryFn: () => billingAdminClient.campaigns(), retry: false, refetchOnWindowFocus: false });
  const [editing, setEditing] = useState<CampaignRow | 'new' | null>(null);
  const [ending, setEnding] = useState<CampaignRow | null>(null);
  const [busy, setBusy] = useState(false);
  const [note, setNote] = useState<Note>(null);
  const refresh = () => client.invalidateQueries({ queryKey: ['billing-admin', key[0], 'campaigns'] });

  async function toggle(row: CampaignRow, active: boolean) {
    setBusy(true); setNote(null);
    try { await billingAdminClient.changeCampaign(row.id, { active }); setEnding(null); await refresh();
      setNote({ kind: 'ok', text: t(active ? 'adminBilling.campaigns.turnedOn' : 'adminBilling.campaigns.ended', { name: row.name }) }); }
    catch (failure) { setNote({ kind: 'error', text: errorText(failure) }); }
    finally { setBusy(false); }
  }
  if (list.isLoading) return <Loader label={t('adminBilling.loading')} />;
  if (list.isError || !list.data) return <Failed onRetry={() => void list.refetch()} />;
  const rows = list.data;
  return <div className="admin-billing-stack">
    <div className="billing-actions"><Button variant="primary" disabled={editing === 'new'} onClick={() => { setEditing('new'); setNote(null); }}>{t('adminBilling.campaigns.new')}</Button></div>
    <Notice note={note} />
    {editing && <CampaignForm key={editing === 'new' ? 'new' : editing.id} row={editing === 'new' ? null : editing} onBack={() => setEditing(null)}
      onDone={text => { setEditing(null); setNote({ kind: 'ok', text }); void refresh(); }} />}
    {ending && <BillingConfirm title={t('adminBilling.campaigns.endTitle', { name: ending.name })} confirmLabel={t('adminBilling.campaigns.end')} busy={busy} danger
      onBack={() => setEnding(null)} onConfirm={() => void toggle(ending, false)}><p>{t('adminBilling.campaigns.endBody')}</p></BillingConfirm>}
    {rows.length === 0 ? <EmptyState title={t('adminBilling.campaigns.emptyTitle')} description={t('adminBilling.campaigns.emptyBody')} />
      : <div className="ui-table-wrap"><table className="ui-table billing-table" aria-label={t('adminBilling.tab.campaigns')}>
        <thead><tr><th scope="col">{t('adminBilling.campaigns.col.name')}</th><th scope="col" className="num">{t('adminBilling.campaigns.col.monthly')}</th><th scope="col" className="num">{t('adminBilling.campaigns.col.annual')}</th>
          <th scope="col">{t('adminBilling.campaigns.col.plans')}</th><th scope="col">{t('adminBilling.campaigns.col.dates')}</th><th scope="col">{t('adminBilling.col.status')}</th>
          <th scope="col" className="num">{t('adminBilling.campaigns.col.used')}</th><th scope="col">{t('adminBilling.col.actions')}</th></tr></thead>
        <tbody>{rows.map(row => { const state = stateOf(row); return <tr key={row.id}>
          <td data-label={t('adminBilling.campaigns.col.name')}><strong>{row.name}</strong>{row.description && <small className="admin-billing-sub">{row.description}</small>}</td>
          <td data-label={t('adminBilling.campaigns.col.monthly')} className="num">{percent(language, row.discount.month)}</td>
          <td data-label={t('adminBilling.campaigns.col.annual')} className="num">{percent(language, row.discount.year)}</td>
          <td data-label={t('adminBilling.campaigns.col.plans')}>{row.plans?.length ? row.plans.join(', ') : t('adminBilling.campaigns.allPlans')}</td>
          <td data-label={t('adminBilling.campaigns.col.dates')}>{dateTime(language, row.starts_at)}<small className="admin-billing-sub">{row.ends_at ? t('adminBilling.campaigns.until', { when: dateTime(language, row.ends_at) }) : t('adminBilling.campaigns.noEnd')}</small></td>
          <td data-label={t('adminBilling.col.status')}><Badge tone={stateTone[state]} mark={state === 'live'}>{t(`adminBilling.campaigns.state.${state}` as MessageKey)}</Badge></td>
          <td data-label={t('adminBilling.campaigns.col.used')} className="num">{whole(language, row.redemptions)}</td>
          <td data-label={t('adminBilling.col.actions')}><div className="billing-actions">
            <Button disabled={busy} onClick={() => { setEditing(row); setNote(null); }} aria-label={t('adminBilling.campaigns.editFor', { name: row.name })}>{t('adminBilling.edit')}</Button>
            {row.active ? <Button variant="danger" disabled={busy} onClick={() => setEnding(row)} aria-label={t('adminBilling.campaigns.endFor', { name: row.name })}>{t('adminBilling.campaigns.end')}</Button>
              : <Button disabled={busy} onClick={() => void toggle(row, true)} aria-label={t('adminBilling.campaigns.onFor', { name: row.name })}>{t('adminBilling.campaigns.turnOn')}</Button>}
          </div></td></tr>; })}</tbody>
      </table></div>}
  </div>;
}

function CampaignForm({ row, onBack, onDone }: { row: CampaignRow | null; onBack: () => void; onDone: (text: string) => void }) {
  const t = useText();
  const errorText = useBillingErrorText();
  const catalog = useBillingCatalog();
  const paid = (catalog.data?.plans ?? []).filter(plan => plan.prices.month || plan.prices.year);
  const [name, setName] = useState(row?.name ?? '');
  const [month, setMonth] = useState(row?.discount.month ? String(row.discount.month) : '');
  const [year, setYear] = useState(row?.discount.year ? String(row.discount.year) : '');
  const [plans, setPlans] = useState<string[]>(row?.plans ?? []);
  const [starts, setStarts] = useState(isoToLocalInput(row?.starts_at));
  const [ends, setEnds] = useState(isoToLocalInput(row?.ends_at));
  const [description, setDescription] = useState(row?.description ?? '');
  const [busy, setBusy] = useState(false);
  const [problem, setProblem] = useState('');
  const zone = Intl.DateTimeFormat().resolvedOptions().timeZone;
  const ready = name.trim() !== '' && (Number(month) > 0 || Number(year) > 0);
  async function submit(event: FormEvent) {
    event.preventDefault();
    if (!ready || busy) return;
    setBusy(true); setProblem('');
    const body = { name: name.trim(), discount: { month: month ? month : null, year: year ? year : null },
      plans: plans.length === 0 || plans.length === paid.length ? null : plans, ends_at: localInputToIso(ends), description: description.trim() || null };
    const start = localInputToIso(starts);
    try {
      if (row) await billingAdminClient.changeCampaign(row.id, { ...body, ...(start ? { starts_at: start } : {}) });
      else await billingAdminClient.createCampaign({ ...body, ...(start ? { starts_at: start } : {}) });
      onDone(t(row ? 'adminBilling.campaigns.saved' : 'adminBilling.campaigns.created', { name: body.name }));
    } catch (failure) { setProblem(errorText(failure)); setBusy(false); }
  }
  return <section className="billing-panel" aria-label={t(row ? 'adminBilling.campaigns.editTitle' : 'adminBilling.campaigns.new')}>
    <h3>{t(row ? 'adminBilling.campaigns.editTitle' : 'adminBilling.campaigns.new')}</h3>
    <p className="billing-hint">{t('adminBilling.campaigns.recipe')}</p>
    <form className="admin-billing-form" noValidate onSubmit={event => void submit(event)}>
      <Field label={t('adminBilling.campaigns.f.name')}>{id => <input id={id} value={name} onChange={event => setName(event.target.value)} />}</Field>
      <div className="billing-form-row">
        <Field label={t('adminBilling.campaigns.f.monthly')} hint={t('adminBilling.campaigns.f.percentHint')}>{(id, hint) =>
          <input id={id} type="number" min={0} max={100} step="0.01" dir="ltr" aria-describedby={hint} value={month} onChange={event => setMonth(event.target.value)} />}</Field>
        <Field label={t('adminBilling.campaigns.f.annual')} hint={t('adminBilling.campaigns.f.percentHint')}>{(id, hint) =>
          <input id={id} type="number" min={0} max={100} step="0.01" dir="ltr" aria-describedby={hint} value={year} onChange={event => setYear(event.target.value)} />}</Field>
      </div>
      <fieldset className="admin-billing-fieldset"><legend>{t('adminBilling.campaigns.f.plans')}</legend>
        {paid.map(plan => <label key={plan.key} className="admin-billing-check"><input type="checkbox" checked={plans.includes(plan.key)}
          onChange={event => setPlans(current => event.target.checked ? [...current, plan.key] : current.filter(item => item !== plan.key))} /><span>{plan.name}</span></label>)}
        <p className="billing-hint">{t('adminBilling.campaigns.f.plansHint')}</p></fieldset>
      <div className="billing-form-row">
        <Field label={t('adminBilling.campaigns.f.starts')} hint={t('adminBilling.campaigns.f.zone', { zone })}>{(id, hint) =>
          <input id={id} type="datetime-local" dir="ltr" aria-describedby={hint} value={starts} onChange={event => setStarts(event.target.value)} />}</Field>
        <Field label={t('adminBilling.campaigns.f.ends')} hint={t('adminBilling.campaigns.f.endsHint')}>{(id, hint) =>
          <input id={id} type="datetime-local" dir="ltr" aria-describedby={hint} value={ends} onChange={event => setEnds(event.target.value)} />}</Field>
      </div>
      <Field label={t('adminBilling.campaigns.f.description')} hint={t('adminBilling.campaigns.f.descriptionHint')}>{(id, hint) =>
        <input id={id} aria-describedby={hint} value={description} maxLength={500} onChange={event => setDescription(event.target.value)} />}</Field>
      {problem && <p role="alert" className="billing-error">{problem}</p>}
      <div className="billing-actions">
        <Button type="submit" variant="primary" disabled={!ready || busy} aria-busy={busy || undefined}>{busy ? t('ui.working') : t(row ? 'adminBilling.campaigns.save' : 'adminBilling.campaigns.create')}</Button>
        <Button disabled={busy} onClick={onBack}>{t('billing.back')}</Button>
      </div>
    </form>
  </section>;
}

// ---- Affiliates ----------------------------------------------------------------------------------------------------------------
const affiliateTone = { pending: 'warning', active: 'success', paused: 'warning', banned: 'danger' } as const;
const noFilter = { q: '', status: '' };

export function AdminAffiliates() {
  const t = useText();
  const { language } = useLanguage();
  const [applied, setApplied] = useState(noFilter);
  const [search, setSearch] = useState('');
  const [status, setStatus] = useState('');
  const [adding, setAdding] = useState(false);
  const [openId, setOpenId] = useState('');
  const [note, setNote] = useState<Note>(null);
  const client = useQueryClient();
  const key = useKey('affiliates', applied);
  const list = useQuery({ queryKey: ['billing-admin', ...key], queryFn: () => billingAdminClient.affiliates(applied), retry: false, refetchOnWindowFocus: false });
  const rows = [...(list.data ?? [])].sort((a, b) => Number(b.status === 'pending') - Number(a.status === 'pending'));   // applications first
  const refresh = () => client.invalidateQueries({ queryKey: ['billing-admin', key[0]] });
  return <div className="admin-billing-stack">
    <form className="admin-billing-filters" role="search" aria-label={t('adminBilling.affiliates.search')} onSubmit={event => { event.preventDefault(); setApplied({ q: search.trim(), status }); }}>
      <Field label={t('adminBilling.affiliates.search')}>{id => <input id={id} type="search" value={search} onChange={event => setSearch(event.target.value)} />}</Field>
      <Field label={t('adminBilling.col.status')}>{id => <select id={id} value={status} onChange={event => setStatus(event.target.value)}>
        <option value="">{t('adminBilling.affiliates.anyStatus')}</option>
        {(['pending', 'active', 'paused', 'banned'] as const).map(value => <option key={value} value={value}>{t(`affiliate.status.${value}` as MessageKey)}</option>)}</select>}</Field>
      <Button type="submit">{t('adminBilling.affiliates.apply')}</Button>
      <Button variant="primary" disabled={adding} onClick={() => { setAdding(true); setNote(null); }}>{t('adminBilling.affiliates.add')}</Button>
    </form>
    <Notice note={note} />
    {adding && <AffiliateForm onBack={() => setAdding(false)} onDone={text => { setAdding(false); setNote({ kind: 'ok', text }); void refresh(); }} />}
    {list.isLoading ? <Loader label={t('adminBilling.loading')} />
      : list.isError ? <Failed onRetry={() => void list.refetch()} />
      : rows.length === 0 ? <EmptyState title={t('adminBilling.affiliates.emptyTitle')} description={t('adminBilling.affiliates.emptyBody')} />
      : <div className="ui-table-wrap"><table className="ui-table billing-table" aria-label={t('adminBilling.tab.affiliates')}>
        <thead><tr><th scope="col">{t('adminBilling.affiliates.col.name')}</th><th scope="col">{t('adminBilling.affiliates.col.code')}</th><th scope="col">{t('adminBilling.col.status')}</th>
          <th scope="col" className="num">{t('adminBilling.affiliates.col.clicks')}</th><th scope="col">{t('adminBilling.col.actions')}</th></tr></thead>
        <tbody>{rows.map(row => <tr key={row.id}>
          <td data-label={t('adminBilling.affiliates.col.name')}><strong>{row.name}</strong>{row.email && <small className="admin-billing-sub" dir="ltr">{row.email}</small>}</td>
          <td data-label={t('adminBilling.affiliates.col.code')} dir="ltr">{row.code}</td>
          <td data-label={t('adminBilling.col.status')}><Badge tone={affiliateTone[row.status] ?? 'neutral'} mark={row.status !== 'active'}>{t(`affiliate.status.${row.status}` as MessageKey)}</Badge></td>
          <td data-label={t('adminBilling.affiliates.col.clicks')} className="num">{whole(language, row.clicks)}</td>
          <td data-label={t('adminBilling.col.actions')}><Button aria-expanded={openId === row.id} aria-label={t('adminBilling.affiliates.openFor', { name: row.name })}
            onClick={() => setOpenId(openId === row.id ? '' : row.id)}>{openId === row.id ? t('adminBilling.close') : t('adminBilling.open')}</Button></td></tr>)}</tbody>
      </table></div>}
    {openId && <AffiliateDetail key={openId} id={openId} onChanged={() => void refresh()} />}
  </div>;
}

function AffiliateForm({ onBack, onDone }: { onBack: () => void; onDone: (text: string) => void }) {
  const t = useText();
  const errorText = useBillingErrorText();
  const [v, setV] = useState({ name: '', email: '', code: '', account: '', notes: '' });
  const [busy, setBusy] = useState(false);
  const [problem, setProblem] = useState('');
  const set = (key: keyof typeof v) => (event: { target: { value: string } }) => { setV(current => ({ ...current, [key]: event.target.value })); setProblem(''); };
  async function submit(event: FormEvent) {
    event.preventDefault();
    if (!v.name.trim() || busy) return;
    setBusy(true); setProblem('');
    try {
      await billingAdminClient.createAffiliate({ name: v.name.trim(), ...(v.email.trim() ? { email: v.email.trim() } : {}), ...(v.code.trim() ? { code: v.code.trim() } : {}),
        ...(v.account.trim() ? { account_id: v.account.trim() } : {}), ...(v.notes.trim() ? { notes: v.notes.trim() } : {}) });
      onDone(t('adminBilling.affiliates.created', { name: v.name.trim() }));
    } catch (failure) { setProblem(errorText(failure)); setBusy(false); }
  }
  return <section className="billing-panel" aria-label={t('adminBilling.affiliates.add')}>
    <h3>{t('adminBilling.affiliates.add')}</h3>
    <form className="admin-billing-form" noValidate onSubmit={event => void submit(event)}>
      <div className="billing-form-row">
        <Field label={t('adminBilling.affiliates.f.name')}>{id => <input id={id} value={v.name} onChange={set('name')} />}</Field>
        <Field label={t('adminBilling.affiliates.f.email')}>{id => <input id={id} type="email" dir="ltr" value={v.email} onChange={set('email')} />}</Field>
      </div>
      <div className="billing-form-row">
        <Field label={t('adminBilling.affiliates.f.code')} hint={t('adminBilling.affiliates.f.codeHint')}>{(id, hint) => <input id={id} dir="ltr" aria-describedby={hint} value={v.code} onChange={set('code')} />}</Field>
        <Field label={t('adminBilling.affiliates.f.account')} hint={t('adminBilling.affiliates.f.accountHint')}>{(id, hint) => <input id={id} dir="ltr" aria-describedby={hint} value={v.account} onChange={set('account')} />}</Field>
      </div>
      <Field label={t('adminBilling.affiliates.f.notes')}>{id => <input id={id} value={v.notes} onChange={set('notes')} />}</Field>
      <p className="billing-hint">{t('adminBilling.affiliates.f.payoutHint')}</p>
      {problem && <p role="alert" className="billing-error">{problem}</p>}
      <div className="billing-actions">
        <Button type="submit" variant="primary" disabled={!v.name.trim() || busy} aria-busy={busy || undefined}>{busy ? t('ui.working') : t('adminBilling.affiliates.create')}</Button>
        <Button disabled={busy} onClick={onBack}>{t('billing.back')}</Button>
      </div>
    </form>
  </section>;
}

function AffiliateDetail({ id, onChanged }: { id: string; onChanged: () => void }) {
  const t = useText();
  const { language } = useLanguage();
  const client = useQueryClient();
  const errorText = useBillingErrorText();
  const key = useKey('affiliate', id);
  const detail = useQuery({ queryKey: ['billing-admin', ...key], queryFn: () => billingAdminClient.affiliate(id), retry: false, refetchOnWindowFocus: false });
  const [note, setNote] = useState<Note>(null);
  const [busy, setBusy] = useState(false);
  const [banning, setBanning] = useState(false);
  const [rates, setRates] = useState<{ dm: string; dy: string; cm: string; cy: string } | null>(null);
  const [adjust, setAdjust] = useState({ amount: '', note: '' });
  const [adjusting, setAdjusting] = useState(false);
  if (detail.isLoading) return <Loader label={t('adminBilling.loading')} />;
  if (detail.isError || !detail.data) return <Failed onRetry={() => void detail.refetch()} />;
  const a: AdminAffiliate = detail.data;
  const currency = a.stats?.earnings.currency ?? 'usd';
  const form = rates ?? { dm: String(a.terms.discount?.month ?? ''), dy: String(a.terms.discount?.year ?? ''), cm: String(a.terms.commission?.month ?? ''), cy: String(a.terms.commission?.year ?? '') };
  const done = async (text: string) => { setNote({ kind: 'ok', text }); await client.invalidateQueries({ queryKey: ['billing-admin', key[0], 'affiliate', id] }); onChanged(); };
  async function act(work: () => Promise<string>) {
    setBusy(true); setNote(null);
    try { await done(await work()); } catch (failure) { setNote({ kind: 'error', text: errorText(failure) }); }
    finally { setBusy(false); }
  }
  const setStatus = (status: AdminAffiliate['status'], message: MessageKey) => act(async () => { await billingAdminClient.changeAffiliate(id, { status }); setBanning(false); return t(message, { name: a.name }); });
  const saveRates = () => act(async () => {
    const pair = (month: string, year: string) => ({ month: month === '' ? null : Number(month), year: year === '' ? null : Number(year) });
    await billingAdminClient.changeAffiliate(id, { terms: { discount: pair(form.dm, form.dy), commission: pair(form.cm, form.cy) } });
    setRates(null); return t('adminBilling.affiliates.ratesSaved', { name: a.name });
  });
  const addAdjustment = () => act(async () => { await billingAdminClient.adjust(id, adjust.amount.trim(), adjust.note.trim()); setAdjust({ amount: '', note: '' }); setAdjusting(false);
    return t('adminBilling.affiliates.adjusted', { name: a.name }); });
  const rate = (field: 'dm' | 'dy' | 'cm' | 'cy', label: MessageKey) => <Field label={t(label)} hint={t('adminBilling.affiliates.rateHint')}>{(fid, hint) =>
    <input id={fid} type="number" min={0} max={100} step="0.01" dir="ltr" aria-describedby={hint} value={form[field]} onChange={event => setRates({ ...form, [field]: event.target.value })} />}</Field>;
  const adjustReady = /^[-+]?\d+(\.\d{1,2})?$/.test(adjust.amount.trim()) && Number(adjust.amount) !== 0 && adjust.note.trim() !== '';
  return <section className="billing-panel" aria-label={t('adminBilling.affiliates.detail', { name: a.name })}>
    <h3>{a.name} <Badge tone={affiliateTone[a.status] ?? 'neutral'} mark={a.status !== 'active'}>{t(`affiliate.status.${a.status}` as MessageKey)}</Badge></h3>
    <Notice note={note} />
    <dl className="billing-stats">
      <div><dt>{t('adminBilling.affiliates.link')}</dt><dd dir="ltr" className="admin-billing-wrap">{a.link ?? `?ref=${a.code}`}</dd></div>
      {a.stats && <><div><dt>{t('affiliate.stats.clicks')}</dt><dd>{whole(language, a.stats.clicks)}</dd></div>
        <div><dt>{t('affiliate.stats.customers')}</dt><dd>{whole(language, a.stats.customers)}</dd></div>
        <div><dt>{t('adminBilling.affiliates.earned')}</dt><dd>{money(language, a.stats.earnings.lifetime_display, currency)}</dd></div>
        <div><dt>{t('affiliate.earn.available')}</dt><dd>{money(language, a.stats.earnings.available_display, currency)}</dd></div></>}
    </dl>
    <div className="billing-actions" role="group" aria-label={t('adminBilling.affiliates.statusActions')}>
      {a.status === 'pending' && <Button variant="primary" disabled={busy} onClick={() => void setStatus('active', 'adminBilling.affiliates.approved')}>{t('adminBilling.affiliates.approve')}</Button>}
      {a.status === 'active' && <Button disabled={busy} onClick={() => void setStatus('paused', 'adminBilling.affiliates.paused')}>{t('adminBilling.affiliates.pause')}</Button>}
      {a.status === 'paused' && <Button disabled={busy} onClick={() => void setStatus('active', 'adminBilling.affiliates.resumed')}>{t('adminBilling.affiliates.resume')}</Button>}
      {a.status === 'banned' && <Button disabled={busy} onClick={() => void setStatus('active', 'adminBilling.affiliates.resumed')}>{t('adminBilling.affiliates.reinstate')}</Button>}
      {a.status !== 'banned' && <Button variant="danger" disabled={busy || banning} onClick={() => setBanning(true)}>{t('adminBilling.affiliates.ban')}</Button>}
    </div>
    {banning && <BillingConfirm title={t('adminBilling.affiliates.banTitle', { name: a.name })} confirmLabel={t('adminBilling.affiliates.ban')} busy={busy} danger onBack={() => setBanning(false)}
      onConfirm={() => void setStatus('banned', 'adminBilling.affiliates.banned')}><p>{t('adminBilling.affiliates.banBody')}</p></BillingConfirm>}
    <fieldset className="admin-billing-fieldset"><legend>{t('adminBilling.affiliates.ratesTitle')}</legend>
      <p className="billing-hint">{t('adminBilling.affiliates.ratesHint')}</p>
      <div className="billing-form-row">{rate('dm', 'adminBilling.affiliates.r.dm')}{rate('dy', 'adminBilling.affiliates.r.dy')}</div>
      <div className="billing-form-row">{rate('cm', 'adminBilling.affiliates.r.cm')}{rate('cy', 'adminBilling.affiliates.r.cy')}</div>
      <div><Button disabled={busy || rates === null} onClick={() => void saveRates()}>{t('adminBilling.affiliates.ratesSave')}</Button></div></fieldset>
    <fieldset className="admin-billing-fieldset"><legend>{t('adminBilling.affiliates.adjustTitle')}</legend>
      <p className="billing-hint">{t('adminBilling.affiliates.adjustHint')}</p>
      <div className="billing-form-row">
        <Field label={t('adminBilling.affiliates.adjustAmount')}>{fid => <input id={fid} inputMode="decimal" dir="ltr" value={adjust.amount} onChange={event => setAdjust({ ...adjust, amount: event.target.value })} />}</Field>
        <Field label={t('adminBilling.affiliates.adjustNote')}>{fid => <input id={fid} value={adjust.note} onChange={event => setAdjust({ ...adjust, note: event.target.value })} />}</Field>
      </div>
      <div><Button disabled={busy || !adjustReady || adjusting} onClick={() => setAdjusting(true)}>{t('adminBilling.affiliates.adjustAdd')}</Button></div>
      {adjusting && <BillingConfirm title={t('adminBilling.affiliates.adjustConfirmTitle')} confirmLabel={t('adminBilling.affiliates.adjustAdd')} busy={busy} onBack={() => setAdjusting(false)} onConfirm={() => void addAdjustment()}>
        <dl><dt>{t('adminBilling.col.affiliate')}</dt><dd>{a.name}</dd><dt>{t('adminBilling.affiliates.adjustAmount')}</dt><dd dir="ltr">{money(language, adjust.amount.trim(), currency)}</dd>
          <dt>{t('adminBilling.affiliates.adjustNote')}</dt><dd>{adjust.note}</dd></dl></BillingConfirm>}
    </fieldset>
  </section>;
}

// ---- Commissions ---------------------------------------------------------------------------------------------------------------
/** Names for affiliate ids, from the same list the Affiliates tab reads. */
function useAffiliateNames() {
  const key = useKey('affiliates', noFilter);
  const list = useQuery({ queryKey: ['billing-admin', ...key], queryFn: () => billingAdminClient.affiliates(noFilter), retry: false, refetchOnWindowFocus: false });
  const names = new Map((list.data ?? []).map(item => [item.id, item.name]));
  return { names, list };
}

export function AdminCommissions() {
  const t = useText();
  const { language } = useLanguage();
  const client = useQueryClient();
  const errorText = useBillingErrorText();
  const { names, list: people } = useAffiliateNames();
  const [affiliate, setAffiliate] = useState('');
  const [status, setStatus] = useState('');
  const [rejecting, setRejecting] = useState<CommissionRow | null>(null);
  const [reason, setReason] = useState('');
  const [busy, setBusy] = useState(false);
  const [note, setNote] = useState<Note>(null);
  const key = useKey('commissions', affiliate, status);
  const list = useQuery({ queryKey: ['billing-admin', ...key], queryFn: () => billingAdminClient.commissions({ affiliate_id: affiliate, status }), retry: false, refetchOnWindowFocus: false });
  async function act(work: () => Promise<unknown>, message: string) {
    setBusy(true); setNote(null);
    try { await work(); setRejecting(null); setReason(''); await client.invalidateQueries({ queryKey: ['billing-admin', key[0]] }); setNote({ kind: 'ok', text: message }); }
    catch (failure) { setNote({ kind: 'error', text: errorText(failure) }); }
    finally { setBusy(false); }
  }
  const rows = list.data ?? [];
  return <div className="admin-billing-stack">
    <div className="admin-billing-filters" role="group" aria-label={t('adminBilling.commissions.filters')}>
      <Field label={t('adminBilling.col.affiliate')}>{id => <select id={id} value={affiliate} onChange={event => setAffiliate(event.target.value)}>
        <option value="">{t('adminBilling.commissions.anyAffiliate')}</option>
        {(people.data ?? []).map(item => <option key={item.id} value={item.id}>{item.name}</option>)}</select>}</Field>
      <Field label={t('adminBilling.col.status')}>{id => <select id={id} value={status} onChange={event => setStatus(event.target.value)}>
        <option value="">{t('adminBilling.affiliates.anyStatus')}</option>
        {(['pending', 'approved', 'paid', 'reversed'] as const).map(value => <option key={value} value={value}>{t(`adminBilling.commissions.status.${value}` as MessageKey)}</option>)}</select>}</Field>
    </div>
    <Notice note={note} />
    {rejecting && <BillingConfirm title={t('adminBilling.commissions.rejectTitle')} confirmLabel={t('adminBilling.commissions.reject')} busy={busy} danger onBack={() => setRejecting(null)}
      onConfirm={() => void act(() => billingAdminClient.reject(rejecting.id, reason.trim() || undefined), t('adminBilling.commissions.rejected'))}>
      <p>{t('adminBilling.commissions.rejectBody', { amount: money(language, rejecting.amount_display, rejecting.currency), name: names.get(rejecting.affiliate_id ?? '') ?? '' })}</p>
      <Field label={t('adminBilling.commissions.reason')}>{id => <input id={id} value={reason} maxLength={255} onChange={event => setReason(event.target.value)} />}</Field></BillingConfirm>}
    {list.isLoading ? <Loader label={t('adminBilling.loading')} />
      : list.isError ? <Failed onRetry={() => void list.refetch()} />
      : rows.length === 0 ? <EmptyState title={t('adminBilling.commissions.emptyTitle')} description={t('adminBilling.commissions.emptyBody')} />
      : <div className="ui-table-wrap"><table className="ui-table billing-table" aria-label={t('adminBilling.tab.commissions')}>
        <thead><tr><th scope="col">{t('affiliate.col.date')}</th><th scope="col">{t('adminBilling.col.affiliate')}</th><th scope="col">{t('affiliate.col.customer')}</th><th scope="col">{t('affiliate.col.plan')}</th>
          <th scope="col" className="num">{t('affiliate.col.sale')}</th><th scope="col" className="num">{t('adminBilling.commissions.rate')}</th><th scope="col" className="num">{t('adminBilling.commissions.commission')}</th>
          <th scope="col">{t('adminBilling.col.status')}</th><th scope="col">{t('adminBilling.col.actions')}</th></tr></thead>
        <tbody>{rows.map(row => <tr key={row.id}>
          <td data-label={t('affiliate.col.date')}>{day(language, row.created_at)}</td>
          <td data-label={t('adminBilling.col.affiliate')}>{names.get(row.affiliate_id ?? '') ?? '—'}</td>
          <td data-label={t('affiliate.col.customer')} dir="ltr">{row.customer ?? '—'}</td>
          <td data-label={t('affiliate.col.plan')}>{row.plan ?? row.note ?? '—'}</td>
          <td data-label={t('affiliate.col.sale')} className="num">{row.kind === 'sale' ? money(language, row.sale_amount_display, row.currency) : '—'}</td>
          <td data-label={t('adminBilling.commissions.rate')} className="num">{percent(language, row.rate)}</td>
          <td data-label={t('adminBilling.commissions.commission')} className="num">{money(language, row.amount_display, row.currency)}</td>
          <td data-label={t('adminBilling.col.status')}>{t(saleStatusKey(row.status))}</td>
          <td data-label={t('adminBilling.col.actions')}><div className="billing-actions">
            {row.status === 'pending' && <Button disabled={busy} aria-label={t('adminBilling.commissions.approveFor', { amount: money(language, row.amount_display, row.currency) })}
              onClick={() => void act(() => billingAdminClient.approve(row.id), t('adminBilling.commissions.approved'))}>{t('adminBilling.commissions.approve')}</Button>}
            {(row.status === 'pending' || row.status === 'available') && !row.payout_id && <Button variant="danger" disabled={busy} aria-label={t('adminBilling.commissions.rejectFor', { amount: money(language, row.amount_display, row.currency) })}
              onClick={() => { setRejecting(row); setNote(null); }}>{t('adminBilling.commissions.reject')}</Button>}
          </div></td></tr>)}</tbody>
      </table></div>}
  </div>;
}

// ---- Payouts -------------------------------------------------------------------------------------------------------------------
/** The details the person sending the money needs, in full: this is the one admin screen that shows them. */
function Details({ details }: { details: Record<string, string> }) {
  const t = useText();
  const entries = Object.entries(details ?? {});
  if (entries.length === 0) return <span>{t('adminBilling.payouts.noDetails')}</span>;
  return <span className="admin-billing-details">{entries.map(([k, v]) => <span key={k}>{detailLabel(k) ? t(detailLabel(k) as MessageKey) : k}: <code dir="ltr">{String(v)}</code></span>)}</span>;
}

export function AdminPayouts() {
  const t = useText();
  const [view, setView] = useState<'due' | 'history'>('due');
  const [note, setNote] = useState<Note>(null);
  return <div className="admin-billing-stack">
    <SegmentedControl label={t('adminBilling.payouts.view')} value={view} onChange={setView}
      options={[{ value: 'due', label: t('adminBilling.payouts.due') }, { value: 'history', label: t('adminBilling.payouts.history') }]} />
    <Notice note={note} />
    {view === 'due' ? <Due onNote={setNote} /> : <History onNote={setNote} />}
  </div>;
}

function Due({ onNote }: { onNote: (note: Note) => void }) {
  const t = useText();
  const { language } = useLanguage();
  const client = useQueryClient();
  const errorText = useBillingErrorText();
  const key = useKey('payouts-due');
  const list = useQuery({ queryKey: ['billing-admin', ...key], queryFn: () => billingAdminClient.payoutsDue(), retry: false, refetchOnWindowFocus: false });
  const [asking, setAsking] = useState<PayoutDue | null>(null);
  const [busy, setBusy] = useState(false);
  const [problem, setProblem] = useState('');
  async function create(due: PayoutDue) {
    setBusy(true); setProblem('');
    try {
      await billingAdminClient.createPayout(due.affiliate_id);
      setAsking(null);
      await client.invalidateQueries({ queryKey: ['billing-admin', key[0]] });
      onNote({ kind: 'ok', text: t('adminBilling.payouts.created', { amount: money(language, due.amount_display, due.currency), name: due.name }) });
    } catch (failure) { setProblem(errorText(failure)); }
    finally { setBusy(false); }
  }
  if (list.isLoading) return <Loader label={t('adminBilling.loading')} />;
  if (list.isError || !list.data) return <Failed onRetry={() => void list.refetch()} />;
  const rows = list.data;
  return <>
    {asking && <BillingConfirm title={t('adminBilling.payouts.createTitle')} confirmLabel={t('adminBilling.payouts.create')} busyLabel={t('adminBilling.payouts.creating')} busy={busy}
      error={problem} onBack={() => { setAsking(null); setProblem(''); }} onConfirm={() => void create(asking)}>
      <dl><dt>{t('adminBilling.col.affiliate')}</dt><dd>{asking.name}</dd>
        <dt>{t('affiliate.col.amount')}</dt><dd className="nums">{money(language, asking.amount_display, asking.currency)}</dd>
        <dt>{t('affiliate.col.method')}</dt><dd>{asking.payout_method ? t(payoutMethodName[asking.payout_method]) : '—'}</dd>
        <dt>{t('adminBilling.payouts.details')}</dt><dd><Details details={asking.payout_details} /></dd></dl>
      <p>{t('adminBilling.payouts.createBody')}</p></BillingConfirm>}
    {rows.length === 0 ? <EmptyState title={t('adminBilling.payouts.dueEmptyTitle')} description={t('adminBilling.payouts.dueEmptyBody')} />
      : <div className="ui-table-wrap"><table className="ui-table billing-table" aria-label={t('adminBilling.payouts.due')}>
        <thead><tr><th scope="col">{t('adminBilling.col.affiliate')}</th><th scope="col" className="num">{t('affiliate.col.amount')}</th><th scope="col" className="num">{t('adminBilling.payouts.sales')}</th>
          <th scope="col">{t('affiliate.col.method')}</th><th scope="col">{t('adminBilling.payouts.details')}</th><th scope="col">{t('adminBilling.col.actions')}</th></tr></thead>
        <tbody>{rows.map(row => <tr key={row.affiliate_id}>
          <td data-label={t('adminBilling.col.affiliate')}><strong>{row.name}</strong><small className="admin-billing-sub" dir="ltr">{row.code}</small></td>
          <td data-label={t('affiliate.col.amount')} className="num">{money(language, row.amount_display, row.currency)}</td>
          <td data-label={t('adminBilling.payouts.sales')} className="num">{whole(language, row.commissions)}</td>
          <td data-label={t('affiliate.col.method')}>{row.payout_method ? t(payoutMethodName[row.payout_method]) : '—'}</td>
          <td data-label={t('adminBilling.payouts.details')}><Details details={row.payout_details} /></td>
          <td data-label={t('adminBilling.col.actions')}><Button variant="primary" disabled={busy || asking !== null} aria-label={t('adminBilling.payouts.createFor', { name: row.name })}
            onClick={() => { setAsking(row); onNote(null); }}>{t('adminBilling.payouts.create')}</Button></td></tr>)}</tbody>
      </table></div>}
  </>;
}

type Step = { kind: 'paid' | 'cancel'; row: PayoutRow };
function History({ onNote }: { onNote: (note: Note) => void }) {
  const t = useText();
  const { language } = useLanguage();
  const client = useQueryClient();
  const errorText = useBillingErrorText();
  const { names } = useAffiliateNames();
  const key = useKey('payouts');
  const list = useQuery({ queryKey: ['billing-admin', ...key], queryFn: () => billingAdminClient.payouts(), retry: false, refetchOnWindowFocus: false });
  const [step, setStep] = useState<Step | null>(null);
  const [reference, setReference] = useState('');
  const [busy, setBusy] = useState(false);
  const [problem, setProblem] = useState('');
  const close = () => { setStep(null); setReference(''); setProblem(''); };
  async function run(work: () => Promise<unknown>, message: string) {
    setBusy(true); setProblem('');
    try { await work(); close(); await client.invalidateQueries({ queryKey: ['billing-admin', key[0]] }); onNote({ kind: 'ok', text: message }); }
    catch (failure) { setProblem(errorText(failure)); }
    finally { setBusy(false); }
  }
  if (list.isLoading) return <Loader label={t('adminBilling.loading')} />;
  if (list.isError || !list.data) return <Failed onRetry={() => void list.refetch()} />;
  const rows = list.data;
  const who = (row: PayoutRow) => names.get(row.affiliate_id) ?? row.affiliate_id;
  const summary = (row: PayoutRow): ReactNode => <dl><dt>{t('adminBilling.col.affiliate')}</dt><dd>{who(row)}</dd>
    <dt>{t('affiliate.col.amount')}</dt><dd className="nums">{money(language, row.amount_display, row.currency)}</dd>
    <dt>{t('affiliate.col.method')}</dt><dd>{row.method ? t(payoutMethodName[row.method]) : '—'}</dd>
    <dt>{t('adminBilling.payouts.details')}</dt><dd><Details details={row.details ?? {}} /></dd></dl>;
  return <>
    {step?.kind === 'paid' && <BillingConfirm title={t('adminBilling.payouts.paidTitle')} confirmLabel={t('adminBilling.payouts.markPaid')} busy={busy} error={problem}
      onBack={close} onConfirm={() => void run(() => billingAdminClient.markPaid(step.row.id, reference.trim()), t('adminBilling.payouts.markedPaid', { name: who(step.row) }))}>
      {summary(step.row)}
      <p>{t('adminBilling.payouts.paidBody')}</p>
      <Field label={t('adminBilling.payouts.reference')} hint={t('adminBilling.payouts.referenceHint')}>{(id, hint) =>
        <input id={id} dir="ltr" aria-describedby={hint} value={reference} maxLength={120} onChange={event => setReference(event.target.value)} />}</Field></BillingConfirm>}
    {step?.kind === 'cancel' && <BillingConfirm title={t('adminBilling.payouts.cancelTitle')} confirmLabel={t('adminBilling.payouts.cancel')} busy={busy} danger error={problem}
      onBack={close} onConfirm={() => void run(() => billingAdminClient.cancelPayout(step.row.id), t('adminBilling.payouts.canceled', { name: who(step.row) }))}>
      {summary(step.row)}<p>{t('adminBilling.payouts.cancelBody')}</p></BillingConfirm>}
    {rows.length === 0 ? <EmptyState title={t('adminBilling.payouts.historyEmptyTitle')} description={t('adminBilling.payouts.historyEmptyBody')} />
      : <div className="ui-table-wrap"><table className="ui-table billing-table" aria-label={t('adminBilling.payouts.history')}>
        <thead><tr><th scope="col">{t('affiliate.col.date')}</th><th scope="col">{t('adminBilling.col.affiliate')}</th><th scope="col" className="num">{t('affiliate.col.amount')}</th><th scope="col">{t('affiliate.col.method')}</th>
          <th scope="col">{t('adminBilling.col.status')}</th><th scope="col">{t('affiliate.col.reference')}</th><th scope="col">{t('adminBilling.col.actions')}</th></tr></thead>
        <tbody>{rows.map(row => <tr key={row.id}>
          <td data-label={t('affiliate.col.date')}>{day(language, row.created_at)}</td>
          <td data-label={t('adminBilling.col.affiliate')}>{who(row)}</td>
          <td data-label={t('affiliate.col.amount')} className="num">{money(language, row.amount_display, row.currency)}</td>
          <td data-label={t('affiliate.col.method')}>{row.method ? t(payoutMethodName[row.method]) : '—'}</td>
          <td data-label={t('adminBilling.col.status')}>{t(({ pending: 'affiliate.payout.pending', paid: 'affiliate.payout.paid', canceled: 'affiliate.payout.canceled' } as Record<string, MessageKey>)[row.status] ?? 'affiliate.sale.other')}</td>
          <td data-label={t('affiliate.col.reference')} dir="ltr">{row.reference ?? '—'}</td>
          <td data-label={t('adminBilling.col.actions')}>{row.status === 'pending' ? <div className="billing-actions">
            <Button variant="primary" disabled={busy || step !== null} aria-label={t('adminBilling.payouts.markPaidFor', { name: who(row) })} onClick={() => { setStep({ kind: 'paid', row }); onNote(null); }}>{t('adminBilling.payouts.markPaid')}</Button>
            <Button disabled={busy || step !== null} aria-label={t('adminBilling.payouts.cancelFor', { name: who(row) })} onClick={() => { setStep({ kind: 'cancel', row }); onNote(null); }}>{t('adminBilling.payouts.cancel')}</Button>
          </div> : '—'}</td></tr>)}</tbody>
      </table></div>}
  </>;
}
