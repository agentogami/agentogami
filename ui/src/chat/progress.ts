// the live progress of one pending answer, as the page shows it. The host's stream carries a step word and its state and nothing
// else (hosts/delivery_widget.py ACTIVITY_STEPS), so this is all a customer ever sees of the agent's work.
import type { ActivityStep } from './api';

/** One progress step of an answer. `done` flips when the host says the step finished. */
export type StepRecord = { step: ActivityStep; done: boolean };

/** A step started or finished. A `done` closes the oldest still-open step with the same key; one that arrives with none open (the page
 * joined the stream late) is kept as a finished step, so the count is honest. Returns a new list. */
export function applyActivity(steps: readonly StepRecord[], step: ActivityStep, state: 'started' | 'done'): StepRecord[] {
  if (state === 'started') return [...steps, { step, done: false }];
  const open = steps.findIndex(each => each.step === step && !each.done);
  if (open < 0) return [...steps, { step, done: true }];
  return steps.map((each, index) => index === open ? { ...each, done: true } : each);
}

/** Elapsed seconds, as the whole seconds between two instants (never negative). */
export function elapsedSeconds(from: number, to: number): number { return Math.max(0, Math.floor((to - from) / 1000)); }

/** `12` seconds then `1:05` from a minute on. Digits in the page's language (Persian digits in `fa`). */
export function formatElapsed(seconds: number, language: string, secondsWord: string): string {
  const digits = new Intl.NumberFormat(language, { useGrouping: false });
  if (seconds < 60) return secondsWord.replace('{n}', digits.format(seconds));
  const minutes = Math.floor(seconds / 60);
  const rest = seconds % 60;
  return `${digits.format(minutes)}:${rest < 10 ? digits.format(0) : ''}${digits.format(rest)}`;
}

/** The steps a stored log may hold: well-formed ones only. */
export function readSteps(value: unknown): StepRecord[] {
  if (!Array.isArray(value)) return [];
  const known = ['search', 'read', 'web', 'work'];
  return value.filter((each): each is StepRecord => !!each && known.includes(each.step) && typeof each.done === 'boolean').slice(0, 200);
}

// the documents the agent is looking in while it works. A title is kept once (no duplicates), at most eight, the latest
// ones winning; the page shows the last three.
export const LOOKING_KEPT = 8;
export const LOOKING_SHOWN = 3;

/** A document the agent looked in: added at the end unless already there. Returns a new list. */
export function addLooking(titles: readonly string[], title: string): string[] {
  return titles.includes(title) ? [...titles] : [...titles, title].slice(-LOOKING_KEPT);
}

/** The titles a stored log may hold: well-formed ones only, no duplicates, at most eight. */
export function readLooking(value: unknown): string[] {
  if (!Array.isArray(value)) return [];
  return value.filter((each): each is string => typeof each === 'string' && each !== '').reduce<string[]>((kept, each) => addLooking(kept, each), []);
}
