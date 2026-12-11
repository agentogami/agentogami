import { useEffect, useLayoutEffect, useRef, useState, type FormEvent } from 'react';
import { CircleAlert, CircleCheck, Trash2, UserPlus } from 'lucide-react';
import { useQuery, useQueryClient } from '@tanstack/react-query';
import { ApiFixError } from '../api/client';
import { peopleClient, type People, type Person, type PersonPlan } from '../api/operatorClient';
import { useApiAuthRevision } from '../hooks/useApiAuthRevision';
import { useAuth } from '../hooks/useAuth';
import { useBillingCatalog } from '../hooks/useBilling';
import { hasMessage, useLanguage, useText, type MessageKey } from '../i18n';
import { usd } from '../components/adminFormat';
import { Badge, Button, ErrorState, Field, Loader } from '../components/ui/primitives';
import './AdminPeople.css';

//  (2): who may sign in to Studio. The deployment file's people are listed read-only (their plan can still be changed);
// the people the admin invited from this page can also be made admin or removed. The host decides every rule (409 set_by_deployment,
// self, stale): the disabled controls here only save a round trip and say why.
/** One table row: the host's id plus whether it is the hidden invite (which shares its id with the deployment person above it). */
const rowKey = (person: Pick<Person, 'id' | 'shadowed'>) => `${person.id}:${person.shadowed ? 'hidden' : 'live'}`;
const plans: PersonPlan[] = ['trial', 'paid'];
type Notice = { kind: 'ok' | 'error'; text: string };

/** The plain sentence for an error code, in the person's language; anything unexpected gets the general one. */
function useErrorText() {
  const t = useText();
  return (failure: unknown): string => {
    if (failure instanceof ApiFixError) {
      const key = `admin.people.err.${failure.code ?? ''}`;
      if (failure.code && hasMessage(key)) return t(key);
      if ([401, 403].includes(failure.status) || (failure.status === 404 && !failure.code)) return t('admin.people.err.denied');
    }
    return t('admin.people.err.generic');
  };
}

/** Today's spend against the day cap as a thin bar. Decoration: the words beside it say the numbers. The fill is a CSS variable. */
function Meter({ spent, cap }: { spent: number; cap: number }) {
  const bar = useRef<HTMLSpanElement>(null);
  const share = cap > 0 ? Math.min(100, Math.max(0, (spent / cap) * 100)) : 100;
  useLayoutEffect(() => { bar.current?.style.setProperty('--fill', String(share)); }, [share]);
  return <span ref={bar} aria-hidden="true" className="people-meter" data-high={share >= 90 || undefined}><span /></span>;
}

export function AdminPeople() {
  const revision = useApiAuthRevision();
  const client = useQueryClient();
  const t = useText();
  const errorText = useErrorText();
  const key = ['admin-people', revision];
  const people = useQuery({ queryKey: key, queryFn: ({ signal }) => peopleClient.read(signal), retry: false, refetchOnWindowFocus: false });
  const [notice, setNotice] = useState<Notice | null>(null);
  const statusRef = useRef<HTMLParagraphElement>(null);
  useEffect(() => { if (notice?.kind === 'ok') statusRef.current?.focus(); }, [notice]);

  if (people.isLoading) return <Loader label={t('admin.people.loading')} />;
  if (people.isError || !people.data) return <ErrorState title={t('admin.people.errorTitle')} description={t('admin.people.errorBody')}>
    <Button onClick={() => void people.refetch()}>{t('admin.people.retry')}</Button></ErrorState>;
  const data = people.data;
  const showBilling = data.people.some(person => person.billing_plan !== undefined);   //  (B7): only once the host sends it

  // A hidden invite has the SAME id as the deployment person that hides it (the host's shape): a row is (id, shadowed), never the id alone.
  const upsert = (person: Person) => client.setQueryData<People>(key, current => current && {
    ...current, people: current.people.some(item => rowKey(item) === rowKey(person))
      ? current.people.map(item => rowKey(item) === rowKey(person) ? person : item) : [...current.people, person] });
  const drop = (gone: Person) => client.setQueryData<People>(key, current => current && { ...current, people: current.people.filter(item => rowKey(item) !== rowKey(gone)) });
  /** A refused change leaves the list as the host has it now (the edit may have been stale, or the person already gone). */
  const refused = (failure: unknown) => {
    setNotice({ kind: 'error', text: errorText(failure) });
    if (failure instanceof ApiFixError && ['stale', 'not_found', 'set_by_deployment', 'self'].includes(failure.code ?? '')) void people.refetch();
  };

  return <div className="people">
    <div className="people-live">
      {notice?.kind === 'ok' && <p ref={statusRef} tabIndex={-1} role="status" className="people-notice people-notice--ok"><CircleCheck aria-hidden="true" strokeWidth={1.75} />{notice.text}</p>}
      {notice?.kind === 'error' && <p role="alert" className="people-notice people-notice--error"><CircleAlert aria-hidden="true" strokeWidth={1.75} />{notice.text}</p>}
    </div>
    {data.people.length === 0 ? <p className="ui-secondary">{t('admin.people.empty')}</p> : <div className="ui-table-wrap">
      <table className="ui-table people-table" aria-label={t('admin.people.table')}>
        <thead><tr>
          <th scope="col">{t('admin.people.col.person')}</th><th scope="col">{t('admin.people.col.plan')}</th>
          <th scope="col">{t('admin.people.col.admin')}</th>{showBilling && <th scope="col">{t('admin.people.col.billing')}</th>}<th scope="col">{t('admin.people.col.spend')}</th>
          <th scope="col">{t('admin.people.col.actions')}</th></tr></thead>
        <tbody>{data.people.map(person => <PersonRow key={rowKey(person)} person={person} showBilling={showBilling}
          // People can share an account, and a plan belongs to the account: other rows may change too, so the list is read again.
          onChanged={(next, text) => { upsert(next); setNotice({ kind: 'ok', text }); void people.refetch(); }}
          onRemoved={gone => { drop(gone); setNotice({ kind: 'ok', text: t('admin.people.removed', { email: gone.email }) }); void people.refetch(); }}
          onRefused={refused} />)}</tbody>
      </table></div>}
    <InviteForm enabled={data.invites_enabled} onInvited={person => { upsert(person); setNotice(null); }} />
  </div>;
}

function PersonRow({ person, showBilling, onChanged, onRemoved, onRefused }: {
  person: Person; showBilling: boolean; onChanged: (next: Person, message: string) => void; onRemoved: (gone: Person) => void; onRefused: (failure: unknown) => void;
}) {
  const t = useText();
  const { language } = useLanguage();
  const auth = useAuth();
  const catalog = useBillingCatalog();
  /** The host sends the plan KEY (`free`, `pro`, ...): the name comes from the public catalog, else the key itself with a capital. */
  const planName = (key: string | null | undefined): string => {
    if (!key) return t('billing.plan.free');
    return catalog.data?.plans.find(plan => plan.key === key)?.name ?? key.charAt(0).toUpperCase() + key.slice(1);
  };
  const [busy, setBusy] = useState(false);
  const [confirming, setConfirming] = useState(false);
  const removeButton = useRef<HTMLButtonElement>(null);
  const confirmNo = useRef<HTMLButtonElement>(null);
  const self = auth.email !== null && auth.email.toLowerCase() === person.email.toLowerCase();
  const byDeployment = person.source === 'deployment';
  const shadowed = person.shadowed;
  // A hidden invite: the deployment file's entry for this email wins, so only Remove (which deletes the invite) is meaningful.
  const removeLocked = (byDeployment || self) && !shadowed;   // removing your own hidden invite is allowed: it is not your admin entry
  const teamMember = person.role === 'member' || person.role === 'builder';   // in another account's team: only Remove (which ends the membership) applies
  const adminLocked = byDeployment || shadowed || self || teamMember;
  const locked = removeLocked || adminLocked;
  const reasonId = `people-reason-${rowKey(person)}`;
  const reason = shadowed ? t('admin.people.reason.shadowed') : byDeployment ? t('admin.people.reason.deployment') : self ? t('admin.people.reason.self')
    : teamMember ? t('admin.people.reason.team') : '';
  const label = person.name ?? person.email;
  // The confirm step is in the row, not a browser dialog: focus moves to its safe choice and comes back to Remove when it closes.
  useEffect(() => { if (confirming) confirmNo.current?.focus(); }, [confirming]);

  async function change(next: { plan?: PersonPlan; admin?: boolean }) {
    setBusy(true);
    try { onChanged(await peopleClient.change(person.id, next), t('admin.people.updated', { email: person.email })); }
    catch (failure) { onRefused(failure); }
    finally { setBusy(false); }
  }
  async function remove() {
    setBusy(true);
    try { await peopleClient.remove(person.id); onRemoved(person); }
    catch (failure) { setConfirming(false); onRefused(failure); }
    finally { setBusy(false); }
  }

  const spend = person.today_spent_usd !== null && person.day_cap_usd !== null
    ? { spent: person.today_spent_usd, cap: person.day_cap_usd } : null;
  return <tr>
    <td data-label={t('admin.people.col.person')}><div className="people-who">
      {person.name && <strong>{person.name}</strong>}<span dir="ltr" className="people-email">{person.email}</span>
      <span className="people-chips">
        {self && <Badge tone="brand">{t('admin.people.you')}</Badge>}
        {shadowed ? <Badge>{t('admin.people.hidden')}</Badge> : byDeployment && <Badge>{t('admin.people.deployment')}</Badge>}
        {teamMember && <Badge>{t(person.role === 'builder' ? 'admin.people.teamBuilder' : 'admin.people.teamMember')}</Badge>}</span></div></td>
    <td data-label={t('admin.people.col.plan')}>
      <select aria-label={t('admin.people.planFor', { email: person.email })} value={person.plan} disabled={busy || shadowed || teamMember}
        aria-describedby={shadowed || teamMember ? reasonId : undefined} title={shadowed || teamMember ? reason : undefined}
        onChange={event => void change({ plan: event.target.value as PersonPlan })}>
        {plans.map(plan => <option key={plan} value={plan}>{t(`admin.people.plan.${plan}`)}</option>)}</select></td>
    <td data-label={t('admin.people.col.admin')}>
      <input type="checkbox" checked={person.admin} disabled={busy || adminLocked} aria-label={t('admin.people.adminFor', { email: person.email })}
        aria-describedby={adminLocked ? reasonId : undefined} title={adminLocked ? reason : undefined}
        onChange={event => void change({ admin: event.target.checked })} /></td>
    {showBilling && <td data-label={t('admin.people.col.billing')}>{person.billing_comped ? <Badge tone="brand">{t('admin.people.comped')}</Badge>
      : <span>{planName(person.billing_plan)}</span>}</td>}
    <td data-label={t('admin.people.col.spend')} className="people-spend"><div>{spend
      ? <><span className="nums">{t('admin.people.spend', { spent: usd(language, spend.spent), cap: usd(language, spend.cap) })}</span>
        <Meter spent={spend.spent} cap={spend.cap} /></>
      : <span aria-label={t('admin.people.noSpend')}>—</span>}</div></td>
    <td data-label={t('admin.people.col.actions')}><div>
      {confirming ? <div className="people-confirm" role="group" aria-label={t('admin.people.removeFor', { email: person.email })}>
        <p>{t('admin.people.confirm', { email: label === person.email ? person.email : `${label} (${person.email})` })}</p>
        <div className="people-actions">
          <Button variant="danger" disabled={busy} aria-busy={busy || undefined} onClick={() => void remove()}>{t('admin.people.confirmYes')}</Button>
          <Button ref={confirmNo} disabled={busy} onClick={() => { setConfirming(false); setTimeout(() => removeButton.current?.focus(), 0); }}>{t('admin.people.confirmNo')}</Button></div></div>
        : <div className="people-actions">
          <Button ref={removeButton} variant="quiet" disabled={busy || removeLocked} aria-label={t('admin.people.removeFor', { email: person.email })}
            aria-describedby={removeLocked ? reasonId : undefined} title={removeLocked ? reason : undefined} onClick={() => setConfirming(true)}>
            <Trash2 aria-hidden="true" strokeWidth={1.75} />{t('admin.people.remove')}</Button></div>}
      {locked && <small id={reasonId} className="people-reason">{reason}</small>}</div></td>
  </tr>;
}

function InviteForm({ enabled, onInvited }: { enabled: boolean; onInvited: (person: Person) => void }) {
  const t = useText();
  const errorText = useErrorText();
  const [email, setEmail] = useState('');
  const [plan, setPlan] = useState<PersonPlan>('trial');
  const [admin, setAdmin] = useState(false);
  const [busy, setBusy] = useState(false);
  const [problem, setProblem] = useState('');
  const [done, setDone] = useState('');
  const doneRef = useRef<HTMLParagraphElement>(null);
  useEffect(() => { if (done) doneRef.current?.focus(); }, [done]);

  if (!enabled) return <section className="people-invite" aria-label={t('admin.people.invite.title')}>
    <h2>{t('admin.people.invite.title')}</h2><p className="people-invite-off">{t('admin.people.invite.off')}</p></section>;

  async function submit(event: FormEvent) {
    event.preventDefault();
    const wanted = email.trim();
    if (!wanted || busy) return;
    setBusy(true); setProblem(''); setDone('');
    try {
      const person = await peopleClient.invite({ email: wanted, plan, admin });
      onInvited(person); setDone(t('admin.people.invite.done', { email: person.email }));
      setEmail(''); setPlan('trial'); setAdmin(false);
    } catch (failure) { setProblem(errorText(failure)); }
    finally { setBusy(false); }
  }
  return <section className="people-invite" aria-label={t('admin.people.invite.title')}>
    <h2>{t('admin.people.invite.title')}</h2>
    <form noValidate onSubmit={event => void submit(event)}>
      <div className="people-invite-fields">
        <Field label={t('admin.people.invite.email')} hint={t('admin.people.invite.emailHint')} className="people-invite-email">{(id, describedBy) => <>
          <input id={id} type="email" dir="ltr" autoComplete="off" value={email} aria-invalid={problem ? true : undefined}
            aria-describedby={[describedBy, problem ? `${id}-error` : undefined].filter(Boolean).join(' ') || undefined}
            onChange={event => { setEmail(event.target.value); setProblem(''); setDone(''); }} />
          {problem && <span id={`${id}-error`} role="alert" className="people-error">{problem}</span>}</>}</Field>
        <Field label={t('admin.people.invite.plan')}>{id => <select id={id} value={plan} onChange={event => setPlan(event.target.value as PersonPlan)}>
          {plans.map(item => <option key={item} value={item}>{t(`admin.people.plan.${item}` as MessageKey)}</option>)}</select>}</Field>
      </div>
      <label className="people-check"><input type="checkbox" checked={admin} onChange={event => setAdmin(event.target.checked)} />{t('admin.people.invite.admin')}</label>
      <div className="people-invite-actions">
        <Button type="submit" variant="primary" disabled={!email.trim() || busy} aria-busy={busy || undefined}>
          <UserPlus aria-hidden="true" strokeWidth={1.75} />{busy ? t('admin.people.invite.busy') : t('admin.people.invite.submit')}</Button></div>
      {done && <p ref={doneRef} tabIndex={-1} role="status" className="people-notice people-notice--ok"><CircleCheck aria-hidden="true" strokeWidth={1.75} />{done}</p>}
    </form></section>;
}
