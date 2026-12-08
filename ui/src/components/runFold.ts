import type { LiveTool } from '../hooks/useKernelRun';

/**  (owner report 2026-11-05): the one rule for "may a finished turn fold to its one summary line", shared by `Studio.tsx` (which
 * decides whether the turn keeps its card) and `RunActivity.tsx` (which draws the line), so the two cannot drift again.
 *
 * `tool.completed` is a live frame that is never replayed. A stream that dropped while a step ran ("Connection interrupted", "Live update
 * missed", "Run ended") leaves that step `closed` for good, though its turn finished. `status` is the turn's SAVED status (the run's GET
 * result, never the stream): a `completed` turn ended every step it started, so a closed step does not stop the fold (its outcome stays unknown: see `foldedSteps`). A failed or refused step
 * never does, and a turn whose saved status is anything but `completed` keeps its closed steps in plain sight. */
export function foldableSteps(tools: readonly LiveTool[], status: string): boolean {
  return tools.every(tool => tool.state === 'done' || (tool.state === 'closed' && status === 'completed'));
}

/** The note a closed step of a folded turn carries (F4, review): the turn finished, but the page never saw this step's end, so its
 * outcome is unknown (the call may even have been refused while the stream was down). It stays `closed`, never a done tick. */
export const UNSEEN_NOTE = 'Outcome not shown';

/** The steps of a turn that folds: each closed step keeps its neutral state with the "outcome not shown" note, not a stale "Run ended". */
export function foldedSteps(tools: readonly LiveTool[]): LiveTool[] {
  return tools.map(tool => tool.state === 'closed' ? { ...tool, note: UNSEEN_NOTE } : tool);
}
