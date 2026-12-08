import { useState } from 'react';
import { useQuery } from '@tanstack/react-query';
import { readTurnCalls, type ConversationSource } from '../api/conversationsClient';
import type { CallOut, ConversationSourceState } from '../api/generated';
import { useApiAuthRevision } from '../hooks/useApiAuthRevision';
import { hasMessage, useLanguage, useText, type MessageKey } from '../i18n';
import { Badge, Button, Loader } from './ui/primitives';
import './TurnCalls.css';

/** "What the agent did" for one answer: its tool calls, read only when the person opens it. The host owns every field: the
 * outcome, the fixed code, the request as the connector sent it (no secret in it) and an excerpt of what came back. Every text is
 * set as a React child in a code block, so markup or an instruction in another system's answer is shown as characters and never
 * acted on. Shape: the conversation detail's data block (ConversationsTab), one disclosure per answer. */

const tones = { ok: 'success', refused: 'warning', failed: 'danger', waiting: 'neutral', running: 'neutral' } as const;
/**  (live check bc1): a code that only repeats its outcome is not printed beside the outcome's words ("Waiting for approval",
 * never "Code awaiting_approval" too). */
const saidByOutcome: Partial<Record<CallOut['outcome'], string>> = { waiting: 'awaiting_approval' };

export function TurnCalls({ workspaceId, source, sessionId, runId }:
  { workspaceId: string; source: ConversationSource; sessionId: string; runId: string }) {
  const t = useText();
  const [open, setOpen] = useState(false);
  return <details className="turn-calls" open={open} onToggle={event => setOpen(event.currentTarget.open)}>
    <summary>{t('conversations.calls.open')}</summary>
    {open && <CallList workspaceId={workspaceId} source={source} sessionId={sessionId} runId={runId} />}
  </details>;
}

function CallList({ workspaceId, source, sessionId, runId }: { workspaceId: string; source: ConversationSource; sessionId: string; runId: string }) {
  const t = useText();
  const revision = useApiAuthRevision();
  const found = useQuery({ queryKey: ['conversations', 'calls', revision, workspaceId, source, sessionId, runId], retry: false,
    queryFn: ({ signal }) => readTurnCalls(workspaceId, source, sessionId, runId, signal) });
  const unavailable = (state: ConversationSourceState) => {
    const key = `conversations.${source}.${state.reason}`;
    return state.reason && hasMessage(key) ? t(key) : state.message || t('conversations.unavailable');
  };
  if (found.isError) return <div className="turn-calls-body" role="status"><p className="conversations-note">{t('conversations.calls.error')}</p>
    <Button onClick={() => void found.refetch()}>{t('conversations.retry')}</Button></div>;
  if (!found.data) return <Loader label={t('conversations.calls.loading')} />;
  const calls = found.data.calls;
  if (!calls) return <p role="status" className="conversations-note">{unavailable(found.data.state)}</p>;
  if (calls.calls.length === 0) return <p className="conversations-note">{t('conversations.calls.empty')}</p>;
  return <div className="turn-calls-body">
    {calls.truncated && <p className="conversations-note">{t('conversations.calls.truncated', { n: calls.calls.length })}</p>}
    <ol className="turn-calls-list">{calls.calls.map((call, index) => <li key={`${index}:${call.tool_call_id}`}><Call call={call} /></li>)}</ol>
  </div>;
}

function Call({ call }: { call: CallOut }) {
  const t = useText();
  const { language } = useLanguage();
  const locale = language === 'en' ? undefined : language;
  const request = call.request;
  const query = request && request.query.length > 0
    ? '?' + request.query.map(([name, value]) => `${name}=${value}`).join('&') : '';
  return <article className="turn-call" aria-label={call.tool}>
    <p className="turn-call-head">
      <code dir="ltr" className="turn-call-tool">{call.tool}</code>
      <Badge mark tone={tones[call.outcome]}>{t(`conversations.calls.outcome.${call.outcome}` as MessageKey)}</Badge>
      {call.code && call.code !== saidByOutcome[call.outcome] && <code dir="ltr">{t('conversations.calls.code', { code: call.code })}</code>}
      {typeof call.duration_s === 'number' && <span>{t('conversations.calls.duration', { s: call.duration_s.toLocaleString(locale, { maximumFractionDigits: 1 }) })}</span>}
      {call.at && <time dateTime={call.at}>{new Date(call.at).toLocaleTimeString(locale)}</time>}
    </p>
    {call.reason && <p dir="auto" className="bidi-auto conversations-note">{t('conversations.calls.reason', { reason: call.reason })}</p>}
    {call.arguments && call.arguments !== '{}' && <>
      <p className="conversations-label">{t('conversations.calls.arguments')}</p>
      <pre dir="ltr"><code>{call.arguments}</code></pre>
    </>}
    {request && <>
      <p className="conversations-label">{t('conversations.calls.request')}</p>
      <pre dir="ltr"><code>{`${request.method} ${request.host}${request.path}${query}`}{request.body ? `\n\n${request.body}` : ''}</code></pre>
      {request.headers.length > 0 && <p className="conversations-note">{t('conversations.calls.headers', { names: request.headers.join(', ') })}</p>}
    </>}
    {typeof call.response_status === 'number' && <p>{t('conversations.calls.status', { status: call.response_status })}</p>}
    {call.untrusted_response && <div role="group" aria-label={t('conversations.calls.response')}>
      <p className="conversations-label">{t('conversations.calls.response')}</p>
      <pre dir="ltr"><code>{call.untrusted_response}</code></pre>
      <p className="conversations-note">{t('conversations.calls.responseNote')}
        {call.response_truncated && <> {t('conversations.calls.responseCut')}</>}</p>
    </div>}
  </article>;
}
