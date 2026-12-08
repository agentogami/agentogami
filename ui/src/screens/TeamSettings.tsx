import { useRef, useState } from 'react';
import { useQuery, useQueryClient } from '@tanstack/react-query';
import { Info, UserPlus, Users } from 'lucide-react';
import { ApiFixError } from '../api/client';
import { newRequestId, teamClient, type OwnerTeam, type TeamPerson } from '../api/teamClient';
import { useAuth } from '../hooks/useAuth';
import { SignInNeeded } from '../components/SignInNeeded';
import { Badge, Button, Card, ConfirmDialog, EmptyState, ErrorState, Field, Loader, Toast } from '../components/ui/primitives';
import { useLanguage, useText } from '../i18n';
import './Team.css';

/** Settings › Team, the owner's page (`/settings/team`). The people invited into this account and the members, an invite by email
 * with the plain note (Google sign-in with that address, the owner's credits, the owner reads team chats), and Remove or Cancel with a
 * confirmation. The host decides every rule (the cap, the day limit, who cannot be invited); its plain sentence is shown as it is. */
export function TeamSettings() {
  const t = useText();
  const auth = useAuth();
  const team = useQuery({ queryKey: ['team'], queryFn: ({ signal }) => teamClient.team(signal), enabled: auth.loaded && auth.team && auth.bySession,
    retry: false });
  let body: React.ReactNode;
  if (!auth.loaded || (team.isLoading && auth.team && auth.bySession)) body = <Loader label={t('team.loading')} />;
  else if (!auth.team) body = <EmptyState icon={Users} title={t('team.off.title')} description={t('team.off.body')} />;
  else if (!auth.bySession) body = <SignInNeeded title={t('team.signin.title')} signedOut={t('team.signin.body')} icon={Users} withSignIn />;
  else if (team.isError || !team.data || team.data.role !== 'owner') body = <ErrorState title={t('team.error.title')} description={t('team.error.body')}>
    <Button onClick={() => void team.refetch()}>{t('team.retry')}</Button></ErrorState>;
  else body = <OwnerPage team={team.data} />;
  return <div className="team-route"><div className="team-page">
    <header><h1>{t('team.title')}</h1><p>{t('team.intro')}</p></header>{body}</div></div>;
}

function OwnerPage({ team }: { team: OwnerTeam }) {
  const t = useText();
  const { language } = useLanguage();
  const client = useQueryClient();
  const auth = useAuth();
  const [email, setEmail] = useState('');
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const [toast, setToast] = useState('');
  const [leaving, setLeaving] = useState<TeamPerson | null>(null);
  const requestId = useRef('');
  const full = team.people.length >= team.limits.people;
  const date = (value: string | null) => value ? new Date(value).toLocaleDateString(language) : '';

  async function invite(event: React.FormEvent) {
    event.preventDefault();
    if (busy || !email.trim()) return;
    requestId.current ||= newRequestId();   // one id per submit, kept on a retry of the same address
    setBusy(true); setError('');
    try {
      const made = await teamClient.invite(email.trim(), requestId.current);
      requestId.current = ''; setEmail('');
      setToast(t('team.invite.done', { email: made.email }));
      await client.invalidateQueries({ queryKey: ['team'] });
    } catch (failure) {
      setError(failure instanceof ApiFixError ? failure.message : t('team.error.body'));
    } finally { setBusy(false); }
  }

  return <>
    <Card className="team-invite" aria-labelledby="team-invite-title">
      <h2 id="team-invite-title">{t('team.invite.title')}</h2>
      {!team.can_invite ? <p className="team-note"><Info aria-hidden="true" strokeWidth={1.75} />{t('team.invite.planNeeded')}</p>
        : <form className="team-invite-form" onSubmit={event => void invite(event)}>
          <Field label={t('team.invite.label')}>{id => <input id={id} type="email" dir="ltr" autoComplete="off" inputMode="email"
            value={email} disabled={busy || full} onChange={event => { setEmail(event.target.value); requestId.current = ''; }} />}</Field>
          <Button type="submit" variant="primary" disabled={busy || full || !email.trim()} aria-busy={busy || undefined}>
            <UserPlus aria-hidden="true" strokeWidth={1.75} />{t('team.invite.button')}</Button>
        </form>}
      <p className="team-note"><Info aria-hidden="true" strokeWidth={1.75} />{t('team.invite.note')}</p>
      {error && <p role="alert" className="team-error">{error}</p>}
    </Card>
    <section className="team-section" aria-labelledby="team-people-title">
      <div className="team-section-head"><h2 id="team-people-title">{t('team.people.title')}</h2>
        <span className="team-count nums">{t('team.people.count', { count: team.people.length, limit: team.limits.people })}</span></div>
      <ul className="team-people">
        <li className="team-person"><div className="team-person-who"><strong dir="ltr">{auth.email}</strong><span>{t('team.people.owner')}</span></div></li>
        {team.people.map(person => <li key={person.id} className="team-person">
          <div className="team-person-who">
            <strong dir="ltr">{person.email}</strong>
            {person.name && <span>{person.name}</span>}
            {person.state === 'pending' && person.expires_at && <span>{t('team.state.expires', { date: date(person.expires_at) })}</span>}
          </div>
          <Badge tone={person.state === 'member' ? 'brand' : 'neutral'}>{t(person.state === 'member' ? 'team.state.member' : 'team.state.pending')}</Badge>
          <Button variant="quiet" onClick={() => setLeaving(person)}>{t(person.state === 'member' ? 'team.remove' : 'team.cancel')}</Button>
        </li>)}
      </ul>
      {team.people.length === 0 && <EmptyState icon={Users} title={t('team.empty.title')} description={t('team.empty.body')} />}
    </section>
    <ConfirmDialog open={leaving !== null} confirmVariant="danger"
      title={leaving ? t(leaving.state === 'member' ? 'team.remove.title' : 'team.cancel.title', { email: leaving.email }) : ''}
      description={leaving ? t(leaving.state === 'member' ? 'team.remove.body' : 'team.cancel.body') : ''}
      confirmLabel={leaving ? t(leaving.state === 'member' ? 'team.remove' : 'team.cancel') : undefined}
      onClose={() => setLeaving(null)}
      onConfirm={async () => {
        if (!leaving) return;
        await teamClient.remove(leaving.id);
        setToast(t(leaving.state === 'member' ? 'team.removed' : 'team.cancelled', { email: leaving.email }));
        await client.invalidateQueries({ queryKey: ['team'] });
      }} />
    {toast && <Toast message={toast} onDismiss={() => setToast('')} />}
  </>;
}
