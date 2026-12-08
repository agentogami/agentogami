import { useQuery } from '@tanstack/react-query';
import { useEffect, useRef } from 'react';
import { useLocation, useNavigate } from 'react-router-dom';
import { getApiAuthRevision } from '../api/client';
import { questionClient } from '../api/questionClient';
import { runOutcome } from '../runOutcome';
import { useRunCursor } from '../hooks/useRunCursor';
import { TerminalQuestions } from './TerminalQuestions';
import { Button, Card, ErrorState, Loader } from './ui/primitives';
import { StreamingMarkdown } from './ui/StreamingMarkdown';
import { statusWords } from './runWords';
import { useText } from '../i18n';
import { SavedBadge } from './SavedBadge';

/** 05.15's native question path only; the full console migration is 05.13. */
export function QuestionRun({ initialRunId, embedded = false, runParameter = 'run' }: {
  initialRunId: string; embedded?: boolean; runParameter?: string;
}) {
  const runId = initialRunId;
  const t = useText();
  const location = useLocation();
  const navigate = useNavigate();
  const setRunCursor = useRunCursor();
  const mounted = useRef(true);
  useEffect(() => { mounted.current = true; return () => { mounted.current = false; }; }, []);
  const reply = typeof location.state?.questionReply === 'string' ? location.state.questionReply : '';
  const result = useQuery({ queryKey: ['question-run', runId],
    queryFn: ({ signal }) => questionClient.result(runId, signal),
    refetchInterval: query => query.state.data && runOutcome(query.state.data.status).terminal ? false : 1000 });
  const terminalQuestion = result.data?.status === 'completed' && result.data.output !== null
    && typeof result.data.output === 'object' && 'questions' in result.data.output;
  const context = useQuery({ queryKey: ['question-context', runId], enabled: terminalQuestion,
    queryFn: ({ signal }) => questionClient.context(runId, signal), retry: false });
  const outcome = result.data ? runOutcome(result.data.status, { reason: result.data.limit_reason,
    output: result.data.output, partial: result.data.partial, source: 'result_get' }) : null;
  return <section className="question-run" aria-label="Agent conversation">
    {!embedded && <h1>{t('qrun.title')}</h1>}
    {!embedded && reply && <Card aria-label="Your answer"><StreamingMarkdown text={reply} /></Card>}
    {result.isLoading && <Loader label={t('console.loadingTurn')} />}
    {result.isError && <ErrorState title={t('console.turnUnavailable')} description={t('console.turnUnavailableText')}>
      <Button onClick={() => void result.refetch()}>{t('console.retryLoading')}</Button></ErrorState>}
    {!embedded && outcome && result.data && <p role="status">{statusWords(t, result.data.status, result.data.limit_reason, outcome.text)} {outcome.saved && <SavedBadge status={result.data.status} />}</p>}
    {context.isLoading && terminalQuestion && <Loader label={t('qrun.question')} />}
    {context.isError && <ErrorState title={t('qrun.questionUnavailable')} description={t('qrun.questionUnavailableText')}>
      <Button onClick={() => void context.refetch()}>{t('qrun.retryQuestion')}</Button></ErrorState>}
    {context.data && (context.data.answerable ? <TerminalQuestions key={runId} answer={context.data.output}
      onAnswer={async input => {
        const revision = getApiAuthRevision();
        const next = await questionClient.reply(context.data, input);
        if (!mounted.current || revision !== getApiAuthRevision()) return;
        setRunCursor(runParameter, next.run_id, { replace: true, state: { questionReply: input } });
      }} /> : <Card>{t('qrun.continued')}
        {context.data.continuation_run_id && <Button onClick={() => {
          const search = new URLSearchParams(location.search);
          search.set(runParameter, context.data.continuation_run_id!);
          navigate({ pathname: location.pathname, search: search.toString() }, { replace: true, state: null });
        }}>{t('qrun.openContinued')}</Button>}
      </Card>)}
    {!embedded && !terminalQuestion && typeof outcome?.content === 'string' && <StreamingMarkdown text={outcome.content} />}
  </section>;
}
