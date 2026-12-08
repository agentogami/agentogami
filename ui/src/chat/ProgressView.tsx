import { Check, ChevronDown, Copy } from 'lucide-react';
import { useEffect, useRef, useState } from 'react';
import type { ActivityStep } from './api';
import type { Messages } from './i18n';
import { elapsedSeconds, formatElapsed, LOOKING_SHOWN, type StepRecord } from './progress';
import { readableSourceTitle } from './sourceTitle';

// what a customer sees of an agent's work. While an answer is pending: typing dots, then one line per step as it comes, and a
// counter of the time spent. When the answer arrives the steps fold into a small disclosure ("3 steps · 24 s"). Only the step word and its
// state ever reach this file; nothing about the agent's tools, arguments or notes does (hosts/delivery_widget.py).
const stepWord = (words: Messages, step: ActivityStep): string =>
  ({ search: words.stepSearch, read: words.stepRead, web: words.stepWeb, work: words.stepWork })[step];

/** Whole seconds since `from`, ticking once a second while mounted. */
function useElapsed(from: number | undefined): number | null {
  const [now, setNow] = useState(() => Date.now());
  useEffect(() => {
    if (from === undefined) return;
    setNow(Date.now());
    const timer = setInterval(() => setNow(Date.now()), 1000);
    return () => clearInterval(timer);
  }, [from]);
  return from === undefined ? null : elapsedSeconds(from, now);
}

function StepList({ steps, words }: { steps: StepRecord[]; words: Messages }) {
  return <ol className="chat-steps" aria-label={words.stepsLabel}>
    {steps.map((each, index) => <li key={index} className={`chat-step${each.done ? ' chat-step--done' : ''}`} data-step={each.step} data-state={each.done ? 'done' : 'started'}>
      {each.done ? <Check aria-hidden="true" strokeWidth={1.75} /> : <span className="chat-step-live" aria-hidden="true" />}
      <span className="chat-step-text">{stepWord(words, each.step)}</span>
      {each.done && <span className="chat-visually-hidden">{words.stepDone}</span>}
    </li>)}
  </ol>;
}

/** "Looking in: a, b, c", the last three documents the agent opened, on one line (a longer line is cut with an ellipsis, it never
 * scrolls sideways). Each title is isolated (bdi), like the Sources list, so a Persian name with numbers keeps its order. */
function LookingIn({ titles, words }: { titles: string[]; words: Messages }) {
  const shown = titles.slice(-LOOKING_SHOWN);
  if (shown.length === 0) return null;
  return <p className="chat-looking">
    <span className="chat-looking-label">{words.lookingIn}{' '}</span>
    {shown.map((title, index) => <span key={title} className="chat-looking-item"><bdi dir="auto" title={title}>{readableSourceTitle({ title, url: null })}</bdi>{index < shown.length - 1 && words.lookingSeparator}</span>)}
  </p>;
}

/** The inside of a pending answer's bubble. with preview text under it (`compact`) the progress shrinks to one row: the step
 * in progress and the time spent, so the text does not jump as steps arrive. */
export function PendingProgress({ steps, startedAt, looking, compact, words, language }: {
  steps: StepRecord[]; startedAt?: number; looking?: string[]; compact?: boolean; words: Messages; language: string }) {
  const seconds = useElapsed(startedAt);
  const shownSteps = compact ? steps.slice(-1) : steps;
  return <div className={`chat-progress${compact ? ' chat-progress--compact' : ''}`}>
    <div className="chat-progress-row">
      {shownSteps.length === 0 ? (compact ? null : <span className="chat-dots" aria-hidden="true"><i /><i /><i /></span>) : <StepList steps={shownSteps} words={words} />}
      {seconds !== null && <span className="chat-elapsed" aria-hidden="true">{formatElapsed(seconds, language, words.seconds)}</span>}
    </div>
    <LookingIn titles={looking ?? []} words={words} />
  </div>;
}

/** The steps of a finished (or stopped) answer, folded: "3 steps · 24 s", open to see them. Nothing when there were none. */
export function StepsFold({ steps, startedAt, endedAt, words, language }: { steps: StepRecord[]; startedAt?: number; endedAt?: number; words: Messages; language: string }) {
  if (steps.length === 0) return null;
  const count = new Intl.NumberFormat(language, { useGrouping: false }).format(steps.length);
  const timed = startedAt !== undefined && endedAt !== undefined;
  const template = timed ? (steps.length === 1 ? words.stepsOne : words.stepsMany) : (steps.length === 1 ? words.stepsOneBare : words.stepsManyBare);
  const summary = template.replace('{count}', count).replace('{time}', timed ? formatElapsed(elapsedSeconds(startedAt, endedAt), language, words.seconds) : '');
  return <details className="chat-fold">
    <summary className="chat-fold-summary"><ChevronDown aria-hidden="true" strokeWidth={1.75} /><span>{summary}</span></summary>
    <StepList steps={steps} words={words} />
  </details>;
}

async function copyToClipboard(text: string): Promise<boolean> {
  try { await navigator.clipboard.writeText(text); return true; } catch { /* No clipboard API (an insecure page): fall back below. */ }
  try {
    const field = document.createElement('textarea');
    field.value = text;
    field.setAttribute('readonly', '');
    field.style.position = 'fixed';
    field.style.insetBlockStart = '-1000px';
    document.body.appendChild(field);
    field.select();
    const copied = document.execCommand('copy');
    field.remove();
    return copied;
  } catch { return false; }
}

/** Copy one finished answer's text. The result is spoken (a status region) and shown ("Copied") for a moment. */
export function CopyAnswer({ text, words }: { text: string; words: Messages }) {
  const [copied, setCopied] = useState(false);
  const timer = useRef<ReturnType<typeof setTimeout>>();
  useEffect(() => () => clearTimeout(timer.current), []);
  const copy = async () => {
    if (!(await copyToClipboard(text))) return;
    setCopied(true);
    clearTimeout(timer.current);
    timer.current = setTimeout(() => setCopied(false), 2000);
  };
  return <>
    <button type="button" className="ui-button ui-button--quiet chat-copy" aria-label={copied ? words.copied : words.copyLabel} onClick={() => void copy()}>
      {copied ? <Check aria-hidden="true" strokeWidth={1.75} /> : <Copy aria-hidden="true" strokeWidth={1.75} />}
      <span>{copied ? words.copied : words.copy}</span>
    </button>
    <span role="status" className="chat-visually-hidden">{copied ? words.copied : ''}</span>
  </>;
}
