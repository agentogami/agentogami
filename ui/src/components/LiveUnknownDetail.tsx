/** A live agent's write that was sent and that nobody could confirm, in the Inbox's detail pane: what the visitor asked, the exact action and
 * its arguments, the conversation on request, and what happened, said by the person who looked. The answer binds to the digest shown
 * (liveInboxClient); it is recorded, nothing is sent again, and the agent may use the action again after it. */
import { useState } from 'react';
import type { DeskUnknown, LiveResolutionBody } from '../api/generated';
import { liveInboxClient, type LiveDecisionResult } from '../api/liveInboxClient';
import { useText } from '../i18n';
import { fieldWords, requestOf } from './actionWords';
import { LiveConversation } from './LiveDeskDetail';
import { RequestDetails } from './RequestDetails';
import { Button } from './ui/primitives';

export function LiveUnknownDetail({ workspaceId, item, onAnswered }: {
  workspaceId: string; item: DeskUnknown; onAnswered: (result: LiveDecisionResult, resolution: LiveResolutionBody['resolution']) => void;
}) {
  const t = useText();
  const [busy, setBusy] = useState(false);
  const [failed, setFailed] = useState<string | null>(null);
  const [conversation, setConversation] = useState(false);
  const answer = async (resolution: LiveResolutionBody['resolution']) => {
    setBusy(true); setFailed(null);
    try {
      const result = await liveInboxClient.resolveUnknown(workspaceId, item, resolution);
      if (result.kind === 'unavailable') setFailed(result.state.message ?? t('inbox.live.unreachable'));
      else onAnswered(result, resolution);
    } catch {
      setFailed(t('run.unknown.saveFailed'));
    } finally {
      setBusy(false);
    }
  };
  const args = Object.entries(item.args), field = fieldWords(args.map(([name]) => name));
  return <div className="live-desk">
    {item.question && <><p className="live-desk-who">{t('inbox.live.asked')}</p>
      <blockquote className="live-desk-quote bidi-auto" dir="auto">{item.question}</blockquote></>}
    <p className="live-desk-who">{t('run.unknown.what')}</p>
    <p className="bidi-auto" dir="auto">{requestOf(item.description).said || item.tool}</p>
    {args.length > 0 && <dl className="live-desk-args" aria-label={t('inbox.live.args')}>
      {args.map(([name, value]) => <div key={name}><dt className="live-desk-name">{field(name)}</dt>
        <dd className="bidi-auto" dir="auto">{typeof value === 'string' ? value : JSON.stringify(value)}</dd></div>)}
    </dl>}
    <RequestDetails description={item.description} />
    <p className="ui-secondary">{t('inbox.live.unknown.help')}</p>
    <div className="ui-actions">
      <Button disabled={busy} onClick={() => void answer('applied')}>{t('run.unknown.happened')}</Button>
      <Button disabled={busy} onClick={() => void answer('not_applied')}>{t('run.unknown.notHappened')}</Button>
    </div>
    {failed && <p role="alert" className="live-desk-error">{failed}</p>}
    {item.conversation && (conversation
      ? <LiveConversation workspaceId={workspaceId} handle={item.conversation} />
      : <div className="ui-actions"><Button variant="quiet" onClick={() => setConversation(true)}>{t('inbox.live.showConversation')}</Button></div>)}
  </div>;
}
