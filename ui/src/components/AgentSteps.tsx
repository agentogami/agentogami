import { Check, CircleAlert } from 'lucide-react';
import { hasMessage, useText, type MessageKey } from '../i18n';
import type { ReviewCard } from '../api/designerFlowClient';
import './AgentSteps.css';

type Phase = ReviewCard['phases'][number];
/** `attention` = a phase failed (the person must decide); `stale` = a phase is out of date because something earlier changed (nothing for the person to decide, so neutral);
 * `report` = a test or review step that did not pass while Go live is open anyway (owner, 2026-11-27): a report to read, neutral, set by the review card. */
export type StepState = 'done' | 'current' | 'attention' | 'stale' | 'report' | 'todo';
export type Step = { key: string; label: MessageKey; state: StepState; reasons: string[] };

/** Agent page track, brief 2026-10-23, designs C and C2. The review's phases in plain words: five steps for a new agent (Listen,
 * Design, Test, Check results, Go live) and four for an agent that is already live (Change, Test, Your decision, Go live). The
 * steps are only a regrouping of the host's phases: a step is done when every phase in it passed, needs the person when one of
 * them failed (its own reason text is kept, under the row); one that is only out of date is neutral, not "needs you", and the first step not done is "now". Nothing
 * here is computed from the designer's words, and no state is set by this page. */
const NEW_AGENT: ReadonlyArray<readonly [string, MessageKey, readonly string[]]> = [
  ['listen', 'agent.steps.listen', ['understand', 'learn']],
  ['design', 'agent.steps.design', ['design', 'build']],
  ['test', 'agent.steps.test', ['self_test']],
  ['check', 'agent.steps.check', ['review']],
  ['live', 'agent.steps.goLive', ['deliver']],
];
const LIVE_AGENT: ReadonlyArray<readonly [string, MessageKey, readonly string[]]> = [
  ['change', 'agent.steps.change', ['understand', 'learn', 'design', 'build']],
  ['test', 'agent.steps.test', ['self_test']],
  ['decision', 'agent.steps.decision', ['review']],
  ['live', 'agent.steps.goLive', ['deliver']],
];

export function stepsOf(phases: ReadonlyArray<Phase>, improving: boolean): Step[] {
  const groups = (improving ? LIVE_AGENT : NEW_AGENT).map(([key, label, members]) => {
    const own = phases.filter(item => members.includes(item.phase));
    // the final test is a report (the host's `REPORT_ONLY`): a failed test is "see the report", never "needs you"
    const state: StepState = own.some(item => item.status === 'failed') ? key === 'test' ? 'report' : 'attention'
      : own.some(item => item.status === 'out_of_date') ? 'stale'
      : own.length > 0 && own.every(item => item.status === 'passed') ? 'done' : 'todo';
    const reasons = own.filter(item => item.status !== 'passed' && item.status !== 'blocked').flatMap(item => item.reasons);
    return { key, label, state, reasons };
  });
  const now = groups.findIndex(item => item.state !== 'done' && item.key !== 'test');   // the test is never the client's step
  return groups.map((item, index) => index === now && item.state === 'todo' ? { ...item, state: 'current' as const } : item);
}

/** The phases the host sent, with their own labels, for Technical details: the raw record the steps summarise. */
export function phaseLabel(item: Phase, t: ReturnType<typeof useText>, language: string): string {
  return item.phase === 'deliver' ? t('review.phase.deliver')
    : language !== 'en' && hasMessage(`review.phase.${item.phase}`) ? t(`review.phase.${item.phase}` as MessageKey) : item.label;
}

export function AgentSteps({ steps }: { steps: ReadonlyArray<Step> }) {
  const t = useText();
  // aria-current marks the one step the agent is at: the first that is not done, never the test (a report beside the steps)
  const now = steps.findIndex(step => step.state !== 'done' && step.key !== 'test');
  return <ol className="agent-steps" aria-label={t('agent.steps.label')}>{steps.map((step, index) =>
    <li key={step.key} data-state={step.state} aria-current={index === now ? 'step' : undefined}>
      <span className="agent-step-mark" aria-hidden="true">{step.state === 'done' ? <Check strokeWidth={1.75} /> : step.state === 'attention' ? <CircleAlert strokeWidth={1.75} /> : index + 1}</span>
      <span className="agent-step-name">{t(step.label)}</span>
      <span className="agent-step-state">{step.state === 'done' ? t('agent.steps.done') : step.state === 'attention' ? t('agent.steps.attention') : step.state === 'stale' ? t('agent.steps.stale') : step.state === 'report' ? t('agent.steps.report') : step.state === 'current' ? t('agent.steps.now') : ''}</span>
    </li>)}</ol>;
}
