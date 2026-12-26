import { create } from 'zustand';

/** Go live and Start are new attempts: what the page read before the host answered one is the previous attempt's, so its failure is not
 * shown for this one. Per workspace: `Infinity` while the request is on its way, then the time the host answered; a read newer than
 * that is this attempt's and is shown as it is. A refused request leaves no mark: nothing new was started.
 * The agent's other open tabs get the same marks once the host has answered (`localStorage` tells them, as store/selfTestPress does), and
 * `heard` moves there: their reads are older than the click, so they are asked again (hooks/useReview). */
export const useAttemptStore = create<{ answered: Record<string, number>; stopping: Record<string, number>; heard: Record<string, number> }>(
  () => ({ answered: {}, stopping: {}, heard: {} }));

const PRESS = 'agentogami_live_press:';
function tellOtherTabs(workspaceId: string, kind: 'answered' | 'stopping', at: number) {
  try { localStorage.setItem(PRESS + workspaceId, `${kind}:${at}`); } catch { /* storage is optional */ }
}
// the browser sends this event to the other tabs only
window.addEventListener('storage', event => {
  if (!event.key?.startsWith(PRESS)) return;
  const workspaceId = event.key.slice(PRESS.length), [kind, time] = (event.newValue ?? '').split(':'), at = Number(time);
  if (!at || (kind !== 'answered' && kind !== 'stopping')) return;
  (kind === 'stopping' ? markStop : mark)(workspaceId, at);
  useAttemptStore.setState(({ heard }) => ({ heard: { ...heard, [workspaceId]: at } }));
});

function mark(workspaceId: string, at: number | null) {
  useAttemptStore.setState(({ answered }) => {
    const { [workspaceId]: _before, ...others } = answered;
    return { answered: at === null ? others : { ...others, [workspaceId]: at } };
  });
}

export async function newAttempt<T>(workspaceId: string, request: () => Promise<T>): Promise<T> {
  mark(workspaceId, Infinity);
  try {
    const result = await request();
    const at = Date.now();
    mark(workspaceId, at);
    tellOtherTabs(workspaceId, 'answered', at);
    return result;
  } catch (reason) {
    mark(workspaceId, null);
    throw reason;
  }
}

function markStop(workspaceId: string, at: number | null) {
  useAttemptStore.setState(({ stopping }) => {
    const { [workspaceId]: _before, ...others } = stopping;
    return { stopping: at === null ? others : { ...others, [workspaceId]: at } };
  });
}

/** Stop is said from the click: a live view read before the host answered it still says "live", so the agent is "stopping" wherever the
 * page shows it, until a newer one is in (the answer itself is one). `Infinity` while the request is on its way; a refused Stop leaves no mark. */
export async function whileStopping<T>(workspaceId: string, request: () => Promise<T>): Promise<T> {
  markStop(workspaceId, Infinity);
  try {
    const result = await request();
    const at = Date.now();
    markStop(workspaceId, at);
    tellOtherTabs(workspaceId, 'stopping', at);
    return result;
  } catch (reason) {
    markStop(workspaceId, null);
    throw reason;
  }
}
