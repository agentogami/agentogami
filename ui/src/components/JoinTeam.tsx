import { useState } from 'react';
import { useQuery } from '@tanstack/react-query';
import { Users } from 'lucide-react';
import { announceIdentityChanged, ApiFixError } from '../api/client';
import { teamClient, type Invitation } from '../api/teamClient';
import { useAuth } from '../hooks/useAuth';
import { Button, Dialog, ErrorState, IconTile } from './ui/primitives';
import { useText } from '../i18n';
import '../screens/Team.css';

/** the Join banner. A person signed in with Google who has an account of their own and a pending team invitation sees one line
 * under the top bar; "See invitation" opens what joining means (the team's agents and credits, the owner reads team chats, their own
 * agents wait) and Join. A refusal (their own agent is live, they are in another team) is the host's plain sentence. */
export function JoinTeam() {
  const auth = useAuth();
  const on = auth.loaded && auth.team && auth.bySession && !auth.member && !auth.builder;   // already in a team: no other invitation
  const offers = useQuery({ queryKey: ['team', 'invitations'], queryFn: ({ signal }) => teamClient.invitations(signal), enabled: on, retry: false });
  const first = on ? offers.data?.invitations[0] : undefined;
  return first ? <Banner offer={first} /> : null;
}

function Banner({ offer }: { offer: Invitation }) {
  const t = useText();
  const [open, setOpen] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const owner = offer.owner_email;
  async function join() {
    if (busy) return;
    setBusy(true); setError('');
    try {
      await teamClient.join(offer.account_ref);
      setOpen(false);
      announceIdentityChanged();   // the person is the team's member from now: Studio reads everything again
    } catch (failure) {
      setError(failure instanceof ApiFixError ? failure.message : t('team.error.body'));
    } finally { setBusy(false); }
  }
  return <div className="team-join" role="region" aria-label={t('team.menu')}>
    <IconTile icon={Users} />
    <p>{owner ? t('join.banner', { owner }) : t('join.bannerNoOwner')}</p>
    <Button variant="primary" onClick={() => setOpen(true)}>{t('join.open')}</Button>
    <Dialog open={open} title={owner ? t('join.title', { owner }) : t('join.titleNoOwner')} onClose={() => { if (!busy) setOpen(false); }}>
      <ul className="team-join-points"><li>{t('join.agents')}</li><li>{t('join.privacy')}</li><li>{t('join.wait')}</li></ul>
      {error && <ErrorState title={t('team.error.title')} description={error} />}
      <div className="ui-actions">
        <Button disabled={busy} onClick={() => setOpen(false)}>{t('join.later')}</Button>
        <Button variant="primary" data-dialog-autofocus disabled={busy} aria-busy={busy || undefined} onClick={() => void join()}>{t('join.confirm')}</Button>
      </div>
    </Dialog>
  </div>;
}
