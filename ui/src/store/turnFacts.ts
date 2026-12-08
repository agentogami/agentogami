import { create } from 'zustand';

/** What the design conversation knows about the designer's turn on screen that no read answers (Studio redesign, slice 2): the step it is
 * on (from the run's own event stream, already in words), when that turn started, the person's messages queued behind it, and whether the
 * person's last message failed to reach the designer. Studio publishes them; the status strip reads them. Platform facts only: nothing
 * here is the designer's words, and nothing here decides anything. */
export type TurnFacts = { runId: string; step: string | null; startedAt: number | null; queued: number; sendFailed: boolean;
  /** When the person's Go live click was answered by the host in this page (proof round 2, bug 7c): the strip says "Going live" at once. */
  deliveredAt: number | null };
const empty: TurnFacts = { runId: '', step: null, startedAt: null, queued: 0, sendFailed: false, deliveredAt: null };

type Store = { byWorkspace: Record<string, TurnFacts>; publish: (workspaceId: string, patch: Partial<TurnFacts>) => void };

export const useTurnStore = create<Store>(set => ({
  byWorkspace: {},
  publish: (workspaceId, patch) => set(state => {
    const before = state.byWorkspace[workspaceId] ?? empty;
    const next = { ...before, ...patch };
    // a new run starts its own step and clock
    if (patch.runId !== undefined && patch.runId !== before.runId) { next.step = patch.step ?? null; next.startedAt = patch.startedAt ?? null; }
    return Object.keys(next).every(key => next[key as keyof TurnFacts] === before[key as keyof TurnFacts]) ? state
      : { byWorkspace: { ...state.byWorkspace, [workspaceId]: next } };
  }),
}));

export function useTurnFacts(workspaceId: string): TurnFacts {
  return useTurnStore(state => state.byWorkspace[workspaceId] ?? empty);
}
