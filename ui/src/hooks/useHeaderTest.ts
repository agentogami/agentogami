import { testOf } from '../api/designerFlowClient';
import type { ReviewCard, SelfTestRun } from '../api/generated';
import { useAgentNext } from '../components/StatusStrip';

/** Whether a self-test of the built version is open on the review card: admitted (no count yet) or running. */
export const testOpen = (card: ReviewCard | undefined): boolean => card !== undefined && (Boolean(card.self_test) || testOf(card).state === 'running');

/** The running self-test as the header says it (the one `GET …/next` read). The review card is another read, a few seconds before or after:
 * whoever shows the count takes it from here, so the page never says two numbers, and what waits for the end of a test waits for both. */
export function useHeaderTest(workspaceId: string): { known: boolean; open: boolean; count: SelfTestRun | null } {
  const next = useAgentNext(workspaceId).data;
  const count = next?.built?.self_test ?? null;
  return { known: next !== undefined, open: count !== null || next?.built?.test?.state === 'running', count };
}
