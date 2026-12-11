import { useEffect, useMemo, useState } from 'react';
import { Link, useParams } from 'react-router-dom';
import { ArrowLeft, Lock } from 'lucide-react';
import type { ChatConfig } from '../chat/api';
import { ChatView } from '../chat/ChatView';
import { teamChatApi } from '../api/teamChatClient';
import { useApiAuthRevision } from '../hooks/useApiAuthRevision';
import { useAuth } from '../hooks/useAuth';
import { useLanguage, useText } from '../i18n';
import { Loader } from '../components/ui/primitives';
import { MODELS_SETTINGS_PATH } from '../components/runWords';
import '../chat/chat.css';
import '../chat/bidi.css';
import './TeamChat.css';

/** a live team agent's team chat, Studio's `/workspaces/<id>/chat`. The public chat page's own view and client (`chat/`), talking
 * to the agent through the platform's team door with the person's Studio sign-in: only signed-in people of the agent's account open it,
 * and their conversations show under Conversations like the public chat's. Signed out, another account, or no team chat: one sentence,
 * never the agent. */
export function TeamChat() {
  const t = useText();
  const { language } = useLanguage();
  const { id = '' } = useParams();
  const revision = useApiAuthRevision();
  const api = useMemo(() => teamChatApi(id), [id, revision]);   // a new sign-in is a new person: a new client, its own tab storage
  const [config, setConfig] = useState<ChatConfig | null>(null);
  const [failed, setFailed] = useState(false);
  useEffect(() => {
    let alive = true;
    setConfig(null); setFailed(false);
    // Signed out, another account's agent, or no team chat now: the host answers each the same, and so does this page
    api.config().then(found => { if (alive) setConfig(found); }, () => { if (alive) setFailed(true); });
    return () => { alive = false; };
  }, [api]);
  useEffect(() => { if (config) document.title = config.title; }, [config]);
  // slice 13: an agent set to follow its visitor speaks the team member's Studio language here (they chose it), not the browser's
  // a team member goes back to the team's agents (the design page is the owner's)
  const { member, team: teamOn, role, signedIn } = useAuth();
  // a message that failed for a reason the owner fixes in Models & Providers (their own key is missing...): the owner gets the link
  const owner = role === 'owner';
  const team = useMemo(() => ({ owner, settings: owner ? <Link to={MODELS_SETTINGS_PATH}>{t('teamChat.openModels')}</Link> : undefined }), [owner, t]);
  const back = member ? '/' : `/workspaces/${encodeURIComponent(id)}/agent/design`;
  return <main id="main-content" className="team-chat">
    <header className="team-chat-head">
      <Link to={back} className="team-chat-back"><ArrowLeft aria-hidden="true" strokeWidth={1.75} />{t(member ? 'member.back' : 'teamChat.back')}</Link>
      <p className="team-chat-who"><Lock aria-hidden="true" strokeWidth={1.75} />{t(member ? 'member.privacy' : teamOn ? 'teamChat.whoTeam' : 'teamChat.who')}</p>
    </header>
    {/* the host answers a stopped agent, another account's and none alike: a signed-in person is told the one step that can help
        (a member asks its owner; the owner or a builder starts it from the agent's page), and only someone signed out is asked to sign in */}
    {failed ? <p role="alert" className="team-chat-gone">{t(!signedIn ? 'teamChat.unavailable' : member ? 'teamChat.notRunning' : 'teamChat.notRunningStart')}</p>
      : !config ? <Loader label={t('teamChat.loading')} />
      : <div className="team-chat-body"><ChatView api={api} config={config.language === 'auto' ? { ...config, language } : config} variant="page" team={team} /></div>}
  </main>;
}
