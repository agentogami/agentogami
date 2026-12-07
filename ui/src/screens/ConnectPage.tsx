import { Plug } from 'lucide-react';
import { Link, useSearchParams } from 'react-router-dom';
import { useQuery } from '@tanstack/react-query';
import { homeClient } from '../api/homeClient';
import { ConnectPanel } from '../components/ConnectPanel';
import { shownAgentName } from '../hooks/agentName';
import { isAuthFailure, SignInNeeded } from '../components/SignInNeeded';
import { Button, EmptyState, ErrorState, Loader } from '../components/ui/primitives';
import { useApiAuthRevision } from '../hooks/useApiAuthRevision';
import { useText } from '../i18n';
import '../components/ConnectPanel.css';
import '../chat/bidi.css';

/**  phase 1: `/connect`, where the website's "Get an API key" lands. Four cases, all calm:
 *  - signed out: the sign-in welcome (the Google button returns here, with the address as it was);
 *  - no live agent: what to do first, with "Design my agent";
 *  - one live agent: its Connect panel;
 *  - several: a plain picker (the choice is in the address, `?agent=`, so a link keeps it). */
export function ConnectPage() {
  const t = useText();
  const revision = useApiAuthRevision();
  const [params] = useSearchParams();
  const agents = useQuery({ queryKey: ['agent-home', revision], retry: false, queryFn: ({ signal }) => homeClient.read(signal) });
  const live = (agents.data?.agents ?? []).filter(agent => agent.status === 'live');
  const chosen = live.length === 1 ? live[0] : live.find(agent => agent.workspace_id === params.get('agent'));
  return <div className="connect-route"><div className="connect-page">
    <header><h1 className="title-wide">{t('connect.page.title')}</h1>{agents.data && live.length > 0 && <p className="ui-secondary">{t('connect.intro')}</p>}</header>
    {agents.isPending ? <Loader label={t('connect.loading')} />
      : agents.isError ? (isAuthFailure(agents.error)
        ? <SignInNeeded title={t('connect.error.signin')} signedOut={t('connect.page.signin')} icon={Plug} withSignIn />
        : <ErrorState title={t('connect.page.error')}><Button onClick={() => void agents.refetch()}>{t('connect.retry')}</Button></ErrorState>)
      : live.length === 0 ? <EmptyState icon={Plug} title={t('connect.page.none.title')} description={t('connect.page.none.body')}>
        <Link className="ui-button ui-button--primary" to="/">{t('connect.page.none.design')}</Link></EmptyState>
      : <>
        {live.length > 1 && <nav aria-label={t('connect.page.pick')}>
          <h2>{t('connect.page.pick')}</h2><p className="ui-secondary">{t('connect.page.pickHint')}</p>
          <ul className="connect-pick">{live.map(agent => <li key={agent.workspace_id}>
            <Link className={`ui-button ui-button--${agent.workspace_id === chosen?.workspace_id ? 'primary' : 'secondary'}`} dir="auto"
              aria-current={agent.workspace_id === chosen?.workspace_id ? 'page' : undefined}
              to={`/connect?agent=${encodeURIComponent(agent.workspace_id)}`}>{shownAgentName(agent.name, t)}</Link></li>)}</ul></nav>}
        {chosen && <section aria-label={shownAgentName(chosen.name, t)}>
          <h2 dir="auto" className="bidi-auto">{shownAgentName(chosen.name, t)}</h2>
          <ConnectPanel key={chosen.workspace_id} workspaceId={chosen.workspace_id} headingLevel={3} showTitle={false} />
        </section>}
      </>}
  </div></div>;
}
