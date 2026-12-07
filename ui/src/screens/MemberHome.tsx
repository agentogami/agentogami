import { useState } from 'react';
import { Link } from 'react-router-dom';
import { useQuery } from '@tanstack/react-query';
import { Bot, Lock, LogOut, MessageSquare } from 'lucide-react';
import { announceIdentityChanged, signOut } from '../api/client';
import { teamClient } from '../api/teamClient';
import { useAuth } from '../hooks/useAuth';
import { Button, ConfirmDialog, EmptyState, ErrorState, IconTile, Loader } from '../components/ui/primitives';
import { useText } from '../i18n';
import './Team.css';

/** what a team member sees instead of Studio (every other page is the owner's, and the host refuses a member there): the team's
 * live agents, each opening the existing team chat (`/workspaces/<id>/chat`), a line that the owner can read team chats, Leave team
 * (with a confirmation) and Sign out. */
export function MemberHome() {
  const t = useText();
  const auth = useAuth();
  const agents = useQuery({ queryKey: ['team', 'agents'], queryFn: ({ signal }) => teamClient.agents(signal), retry: false });
  const [leaving, setLeaving] = useState(false);
  const [signingOut, setSigningOut] = useState(false);
  const list = agents.data?.agents ?? [];
  return <div className="team-route"><div className="team-page">
    <header>
      <h1>{t('member.title')}</h1>
      <p>{auth.teamOwnerEmail ? t('member.intro', { owner: auth.teamOwnerEmail }) : t('member.introNoOwner')}</p>
      <p className="team-note"><Lock aria-hidden="true" strokeWidth={1.75} />{t('member.privacy')}</p>
    </header>
    <section className="team-section" aria-labelledby="member-agents-title">
      <h2 id="member-agents-title">{t('member.agents.title')}</h2>
      {agents.isLoading ? <Loader label={t('member.agents.loading')} />
        : agents.isError ? <ErrorState title={t('member.agents.error')}><Button onClick={() => void agents.refetch()}>{t('team.retry')}</Button></ErrorState>
        : list.length === 0 ? <EmptyState icon={Bot} title={t('member.agents.empty.title')} description={t('member.agents.empty.body')} />
        : <ul className="team-agents">{list.map(agent => <li key={agent.workspace_id}>
          <Link className="team-agent ui-card--link" to={`/workspaces/${encodeURIComponent(agent.workspace_id)}/chat`}>
            <IconTile icon={MessageSquare} /><span>{t('member.agents.open', { name: agent.name })}</span></Link></li>)}</ul>}
    </section>
    <div className="team-actions">
      <Button onClick={() => setLeaving(true)}>{t('member.leave')}</Button>
      <Button variant="quiet" disabled={signingOut} aria-busy={signingOut || undefined} onClick={async () => {
        setSigningOut(true);
        try { await signOut(); } finally { setSigningOut(false); }
      }}><LogOut aria-hidden="true" strokeWidth={1.75} />{t('shell.signOut')}</Button>
    </div>
    <ConfirmDialog open={leaving} confirmVariant="danger" title={t('member.leave.title')} description={t('member.leave.body')}
      confirmLabel={t('member.leave')} onClose={() => setLeaving(false)}
      onConfirm={async () => { await teamClient.leave(); announceIdentityChanged(); }} />
  </div></div>;
}
