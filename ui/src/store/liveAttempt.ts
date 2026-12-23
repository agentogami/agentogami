import { create } from 'zustand';

/** Go live and Start are new attempts: what the page read before the host answered one is the previous attempt's, so its failure is not
 * shown for this one. Per workspace: `Infinity` while the request is on its way, then the time the host answered; a read newer than
 * that is this attempt's and is shown as it is. A refused request leaves no mark: nothing new was started. */
export const useAttemptStore = create<{ answered: Record<string, number> }>(() => ({ answered: {} }));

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
    mark(workspaceId, Date.now());
    return result;
  } catch (reason) {
    mark(workspaceId, null);
    throw reason;
  }
}
