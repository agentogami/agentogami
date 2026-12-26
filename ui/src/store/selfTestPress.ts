import { useSyncExternalStore } from 'react';

/** The person's own press of "Run the self-test again", for every place that offers it: the test report, the notice under it, the Tests
 * page, and the same pages in another tab (`localStorage` tells them). `sending:<time>` while the request is on its way, `accepted:<time>`
 * once the host took it; a refused press leaves nothing. The host decides whether a test runs: a press only says which reads are too old
 * to know of it. */
const SENDING_MS = 60_000;   // NET-NEW: a tab closed while its request was on its way holds the button back in the others for this long at most
const keyOf = (workspaceId: string) => `agentogami_selftest_press:${workspaceId}`;
const kept = new Map<string, string>();   // only where the browser keeps no storage
const listeners = new Set<() => void>();

function read(workspaceId: string): string {
  try { return localStorage.getItem(keyOf(workspaceId)) ?? ''; } catch { return kept.get(workspaceId) ?? ''; }
}
export function markPress(workspaceId: string, state: 'sending' | 'accepted' | null): void {
  const value = state === null ? '' : `${state}:${Date.now()}`;
  kept.set(workspaceId, value);
  try { if (value) localStorage.setItem(keyOf(workspaceId), value); else localStorage.removeItem(keyOf(workspaceId)); } catch { /* storage is optional */ }
  for (const listener of listeners) listener();
}
function subscribe(listener: () => void) {
  listeners.add(listener);
  window.addEventListener('storage', listener);
  return () => { listeners.delete(listener); window.removeEventListener('storage', listener); };
}

/** The last press, as a value that changes with each step of it. */
export function useSelfTestPress(workspaceId: string): string { return useSyncExternalStore(subscribe, () => read(workspaceId)); }

/** Whether the page does not know yet if the pressed test runs: the request is on its way, or no read of the review card (`readAt`) came
 * in after the host took it. */
export function pressWaits(press: string, readAt: number): 'sending' | 'accepted' | null {
  const [state, at] = press.split(':');
  if (state === 'sending') return Date.now() - Number(at) < SENDING_MS ? 'sending' : null;
  return state === 'accepted' && readAt <= Number(at) ? 'accepted' : null;
}

/** The host starts a self-test from a short run of its own in the Brain's session (`hosts/quality_route.py`), which ends before the press
 * is answered. While the press is on its way, a run the page had not seen before it is that one: no turn of the Brain, so nothing says
 * the Brain works. A refused press leaves no such run (a turn that held the session is why it was refused). */
const runs = new Map<string, { before: string; starter: string }>();
export function startsSelfTest(workspaceId: string, press: string, runId: string | undefined): boolean {
  if (!runId) return false;
  let kept = runs.get(workspaceId);
  if (!kept) runs.set(workspaceId, kept = { before: '', starter: '' });
  if (pressWaits(press, Infinity) === 'sending') { if (runId !== kept.before) kept.starter = runId; }
  else {
    if (!press) kept.starter = '';
    if (runId !== kept.starter) kept.before = runId;
  }
  return runId === kept.starter;
}
