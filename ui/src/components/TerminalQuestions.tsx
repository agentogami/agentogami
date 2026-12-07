import { useRef, useState } from 'react';
import type { QuestionAnswer } from '../api/generated';
import { ApiFixError } from '../api/client';
import { Button, Card, ErrorState } from './ui/primitives';
import { StreamingMarkdown } from './ui/StreamingMarkdown';
import '../chat/bidi.css';
import { useScopeAttributes, useText } from '../i18n';

type Answer = { selected: readonly string[]; free: string };

// Ported with changes from hermes-agent@0a374d167 tools/clarify_tool.py:
// mark_recommended/strip_recommended: decorate only the first of several choices,
// once. The label is presentation; a reply contains only the user's chosen text.
const recommendation = /\s*\(recommended\)\s*$/i;
export function bareChoice(value: string): string { return value.trim().replace(recommendation, '').trim(); }
export function choiceLabel(value: string, index: number, count: number, recommended: string): string {
  return index === 0 && count > 1 ? `${bareChoice(value)} ${recommended}` : value;
}

export function TerminalQuestions({ answer, onAnswer }: {
  answer: QuestionAnswer; onAnswer: (input: string) => Promise<void>;
}) {
  const t = useText();
  const scope = useScopeAttributes();
  const [answers, setAnswers] = useState<Answer[]>(() => answer.questions.map(() => ({ selected: [], free: '' })));
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const inFlight = useRef(false);
  const attempted = useRef<string | null>(null);
  const submitted = useRef(false);
  const locked = busy || attempted.current !== null || submitted.current;

  async function submit(input: string) {
    if (inFlight.current || submitted.current || !input.trim()) return;
    if (attempted.current !== null && attempted.current !== input) return;
    inFlight.current = true; attempted.current = input; setBusy(true); setError('');
    try { await onAnswer(input); submitted.current = true; }
    catch (reason) {
      setError(reason instanceof ApiFixError && reason.status === 409
        ? t('questions.busy409')
        : t('questions.failed'));
    } finally { inFlight.current = false; setBusy(false); }
  }
  const isAnswered = (entry: Answer) => entry.selected.length > 0 || entry.free.trim().length > 0;
  const combined = answers.map(entry => [...entry.selected, ...(entry.free.trim() ? [entry.free.trim()] : [])].join(', ')).join('\n');
  function choose(index: number, raw: string) {
    if (locked) return;
    const question = answer.questions[index];
    const value = bareChoice(raw);
    if (answer.questions.length === 1 && !question.multi_select) { void submit(value); return; }
    setAnswers(previous => previous.map((entry, position) => position !== index ? entry : {
      selected: question.multi_select ? (entry.selected.includes(value)
        ? entry.selected.filter(choice => choice !== value) : [...entry.selected, value]) : [value],
      free: question.multi_select ? entry.free : '',
    }));
  }
  return <Card className="terminal-questions" aria-label={t('questions.region')} aria-busy={busy} {...scope}>
    <p>{t('questions.complete')}</p>
    {answer.questions.map((question, index) => <fieldset key={`q${index}`} disabled={locked}>
      <legend><StreamingMarkdown text={question.question} /></legend>
      <div className="question-choices">
        {question.choices?.map((choice, choiceIndex) => <Button key={`q${index}-c${choiceIndex}`} dir="auto"
          aria-pressed={question.multi_select || answer.questions.length > 1 ? answers[index].selected.includes(bareChoice(choice)) : undefined}
          onClick={() => choose(index, choice)}>{choiceLabel(choice, choiceIndex, question.choices!.length, t('questions.recommended'))}</Button>)}
      </div>
      <label className="ui-field">{t('questions.somethingElse')}{answer.questions.length > 1 ? t('questions.questionN', { n: index + 1 }) : ''}
        <input dir="auto" value={answers[index].free} onChange={event => {
          const free = event.target.value;
          setAnswers(previous => previous.map((entry, position) => position !== index ? entry
            : { selected: question.multi_select ? entry.selected : [], free }));
        }} onKeyDown={event => {
          if (event.key === 'Enter' && answer.questions.length === 1 && !question.multi_select && answers[index].free.trim()) {
            event.preventDefault(); void submit(answers[index].free.trim());
          }
        }} />
      </label>
    </fieldset>)}
    {error && <ErrorState title={t('questions.notConfirmed')} description={error}>
      <Button onClick={() => void submit(attempted.current!)}>{t('questions.retry')}</Button>
    </ErrorState>}
    {!error && <div className="ui-actions"><Button variant="primary"
      disabled={locked || !answers.every(isAnswered)} onClick={() => void submit(combined)}>{busy ? t('questions.sending') : t('questions.send')}</Button></div>}
  </Card>;
}
