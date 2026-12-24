/** RF-53: one card a live agent waits on (a write, or a hand-off to a person), in the Inbox's detail pane: what the visitor asked, the exact action and its
 * arguments, when it expires, the conversation so far on request, and Approve / Reject. The decision binds to the revision and the
 * digest of what is shown here (liveInboxClient); the host decides only for this click. */
import { useState } from 'react';
import { useQuery } from '@tanstack/react-query';
import type { DeskApproval, DeskReach } from '../api/generated';
import { readConversation } from '../api/conversationsClient';
import { liveInboxClient, type LiveDecisionResult } from '../api/liveInboxClient';
import { approvalRemainingLabel, DecisionLine } from './KernelApprovalCard';
import { emailScope, type EmailScope } from './approvalPresentation';
import { Button, Dialog, Loader } from './ui/primitives';
import { RuleForm } from './LiveRules';
import { fieldWords, requestOf } from './actionWords';
import { RequestDetails } from './RequestDetails';
import { useLanguage, useText } from '../i18n';

const shown = (value: unknown) => typeof value === 'string' ? value : JSON.stringify(value);

/** The conversation so far, read where it is kept (the agent's own redacted transcript), only when the person asks for it. */
export function LiveConversation({ workspaceId, handle }: { workspaceId: string; handle: string }) {
  const t = useText();
  const read = useQuery({ queryKey: ['live-desk-conversation', workspaceId, handle],
    queryFn: ({ signal }) => readConversation(workspaceId, 'live', handle, signal), retry: false });
  if (read.isLoading) return <Loader label={t('inbox.live.loadingConversation')} />;
  const turns = read.data?.conversation?.turns;
  if (read.isError || !turns) return <p className="ui-secondary">{t('inbox.live.conversationUnavailable')}</p>;
  return <ol className="live-desk-turns" aria-label={t('inbox.live.conversation')}>
    {turns.map(turn => <li key={turn.run_id}>
      <p className="live-desk-who">{t('inbox.live.visitor')}</p><p className="bidi-auto" dir="auto">{turn.question}</p>
      {turn.answer && <><p className="live-desk-who">{t('inbox.live.agent')}</p><p className="bidi-auto" dir="auto">{turn.answer}</p></>}
    </li>)}
  </ol>;
}

/** a live agent's email, as its own card shows it: the recipient, the subject and the whole message that will go out. */
function LiveEmail({ email }: { email: EmailScope }) {
  const t = useText();
  return <>
    <dl className="live-desk-args" aria-label={t('approval.email.region')}>
      <div><dt className="live-desk-name">{t('approval.email.to')}</dt><dd translate="no" dir="ltr">{email.to}</dd></div>
      <div><dt className="live-desk-name">{t('approval.email.subject')}</dt><dd className="bidi-auto" dir="auto">{email.subject}</dd></div>
      <div><dt className="live-desk-name">{t('approval.email.body')}</dt>
        <dd className="live-desk-email-body bidi-auto" dir="auto">{email.body}</dd></div>
    </dl>
    <p className="ui-secondary">{t('approval.email.note')}</p>
  </>;
}

/** how the team can reach the visitor of a hand-off: what the visitor typed on the chat page, the client's own
 * signed user id, or a plain line that there is no way to reach them. Staff answer outside the chat. */
export function LiveReach({ reach }: { reach: DeskReach | null | undefined }) {
  const t = useText();
  if (!reach || reach.kind === 'none' || !reach.value) return <p className="live-desk-reach" data-reach="none">{t('inbox.live.reachNone')}</p>;
  const label = t(reach.kind === 'email' ? 'inbox.live.reachEmail' : reach.kind === 'phone' ? 'inbox.live.reachPhone' : 'inbox.live.reachSigned');
  const href = reach.kind === 'email' ? `mailto:${reach.value}` : reach.kind === 'phone' ? `tel:${reach.value}` : null;
  return <dl className="live-desk-args live-desk-reach" aria-label={t('inbox.live.reach')}>
    <div><dt className="live-desk-who">{label}</dt>
      <dd translate="no" dir="ltr">{href ? <a href={href}>{reach.value}</a> : reach.value}</dd></div>
    {reach.name && <div><dt className="live-desk-who">{t('inbox.live.reachName')}</dt><dd className="bidi-auto" dir="auto">{reach.name}</dd></div>}
  </dl>;
}

export function LiveApprovalDetail({ workspaceId, approval, now, onDecided, missed = false }: {
  workspaceId: string; approval: DeskApproval; now: number; onDecided: (result: LiveDecisionResult) => void; missed?: boolean;
}) {
  const t = useText();
  const { language } = useLanguage();
  const [busy, setBusy] = useState<'approve' | 'deny' | null>(null);
  const [result, setResult] = useState<LiveDecisionResult | null>(null);
  const [failed, setFailed] = useState(false);
  const [conversation, setConversation] = useState(false);
  const [ruling, setRuling] = useState(false);
  const [ruleSet, setRuleSet] = useState(false);
  const expired = Date.parse(approval.expires_at) <= now;
  const decide = async (decision: 'approve' | 'deny') => {
    setBusy(decision); setFailed(false);
    try {
      const answer = await liveInboxClient.decideApproval(workspaceId, approval, decision);
      setResult(answer);
      if (answer.kind !== 'unavailable') onDecided(answer);
    } catch {
      setFailed(true);
    } finally {
      setBusy(null);
    }
  };
  const handoff = approval.kind === 'handoff';
  const email = handoff ? null : emailScope(approval);
  const message = result === null ? null
    : result.kind === 'decided' ? (result.status === 'denied' ? t(handoff ? 'inbox.live.closed' : 'inbox.live.rejected')
      : t(handoff ? 'inbox.live.taken' : 'inbox.live.approved'))
    : result.kind === 'conflict' ? t('inbox.live.conflict')
    : result.kind === 'gone' ? t('inbox.live.gone')
    : result.state.message ?? t('inbox.live.unreachable');
  const args = Object.entries(approval.args), field = fieldWords(args.map(([name]) => name));
  const reason = handoff && typeof approval.args.reason === 'string' ? approval.args.reason : null;
  // A hand-off shows the agent's summary and why, and its conversation at once: reading it is what taking it over means.
  const open = conversation || handoff;
  return <div className="live-desk">
    {approval.question && <><p className="live-desk-who">{t('inbox.live.asked')}</p>
      <blockquote className="live-desk-quote bidi-auto" dir="auto">{approval.question}</blockquote></>}
    {handoff ? <>
      <p className="bidi-auto" dir="auto">{typeof approval.args.summary === 'string' ? approval.args.summary : ''}</p>
      {reason && <p className="ui-secondary">{t(reason === 'visitor_asked' ? 'inbox.live.reasonAsked'
        : reason === 'client_rule' ? 'inbox.live.reasonRule' : 'inbox.live.reasonCannot')}</p>}
      <LiveReach reach={approval.reach} />
    </> : email ? <LiveEmail email={email} /> : <>
      <p className="bidi-auto" dir="auto">{requestOf(approval.description).said || approval.tool}</p>
      {args.length > 0 && <dl className="live-desk-args" aria-label={t('inbox.live.args')}>
        {args.map(([name, value]) => <div key={name}><dt className="live-desk-name">{field(name)}</dt><dd className="bidi-auto" dir="auto">{shown(value)}</dd></div>)}
      </dl>}
      <RequestDetails description={approval.description} />
    </>}
    {missed ? <p className="ui-secondary">{t('inbox.live.missed')}</p>
      : <p className="ui-secondary">{approvalRemainingLabel(Date.parse(approval.expires_at), now, t, language)}</p>}
    {missed ? null : message !== null ? <DecisionLine message={message} />
      : <div className="ui-actions">
        <Button variant="primary" disabled={busy !== null || expired} aria-busy={busy === 'approve' || undefined}
          onClick={() => void decide('approve')}>{t(handoff ? 'inbox.live.take' : 'inbox.live.approve')}</Button>
        <Button disabled={busy !== null || expired} aria-busy={busy === 'deny' || undefined}
          onClick={() => void decide('deny')}>{t(handoff ? 'inbox.live.close' : 'inbox.live.reject')}</Button>
      </div>}
    {failed && <p role="alert" className="live-desk-error">{t('inbox.live.failed')}</p>}
    {!handoff && (ruleSet ? <p role="status" className="ui-secondary">{t('inbox.rules.set')}</p>
      : <div className="ui-actions"><Button variant="quiet" onClick={() => setRuling(true)}>{t('inbox.rules.always')}</Button></div>)}
    <Dialog open={ruling} title={t('inbox.rules.formTitle')} onClose={() => setRuling(false)}>
      <RuleForm workspaceId={workspaceId} approval={approval} onCancel={() => setRuling(false)}
        onDone={() => { setRuling(false); setRuleSet(true); }} />
    </Dialog>
    {approval.conversation && (open
      ? <LiveConversation workspaceId={workspaceId} handle={approval.conversation} />
      : <div className="ui-actions"><Button variant="quiet" onClick={() => setConversation(true)}>{t('inbox.live.showConversation')}</Button></div>)}
  </div>;
}
