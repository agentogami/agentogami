import { CircleCheck, CircleX } from 'lucide-react';
import type { ProbeResult } from '../api/providersClient';
import { useText, type MessageKey } from '../i18n';
import { useNumber } from './hostPhrases';
import { Badge } from './ui/primitives';

const STEP_WORDS: Record<string, MessageKey> = { reach: 'models.probe.reach', key: 'models.probe.key', live: 'models.probe.live', context: 'models.probe.context' };

/** A provider test as the host ran it: each step (reach, key, a short live answer, for a local Ollama model the context it
 * gives), its outcome in plain words and, for the live answer, how long it took. Shown exactly as reported; nothing is inferred. */
export function ProbeSteps({ result }: { result: ProbeResult }) {
  const t = useText();
  const num = useNumber();
  const word = (outcome: string) => {
    const key = `models.probe.outcome.${outcome}` as MessageKey;
    const said = t(key);
    return said === key ? outcome : said;
  };
  // The context step says both figures and how to raise the first, on a line of its own: the command's number has no separators.
  const detail = (step: ProbeResult['steps'][number]) => t(`models.probe.contextOutcome.${step.outcome}` as MessageKey, {
    have: num(step.context_tokens ?? 0), need: num(step.required_tokens ?? 0), needRaw: String(step.required_tokens ?? '') });
  return <div className="probe-steps" role="status" aria-label={t('models.probe.title')}>
    <div className="probe-steps-head">
      <strong>{t('models.probe.title')}</strong>
      <Badge mark tone={result.ok ? 'success' : 'danger'}>{t(result.ok ? 'models.probe.passed' : 'models.probe.failed')}</Badge>
    </div>
    <ol>
      {result.steps.map(step => <li key={step.step} data-ok={step.ok || undefined}>
        {step.ok ? <CircleCheck aria-hidden="true" strokeWidth={1.75} /> : <CircleX aria-hidden="true" strokeWidth={1.75} />}
        <span>{STEP_WORDS[step.step] ? t(STEP_WORDS[step.step]) : step.step}</span>
        <span className="probe-steps-outcome nums">
          {word(step.outcome)}
          {typeof step.total_ms === 'number' && ` · ${t('models.probe.latency', { ms: num(step.total_ms) })}`}
          {typeof step.first_word_ms === 'number' && ` · ${t('models.probe.firstWord', { ms: num(step.first_word_ms) })}`}
        </span>
        {step.step === 'context' && <span className="probe-steps-detail">{detail(step)}</span>}
      </li>)}
    </ol>
  </div>;
}
