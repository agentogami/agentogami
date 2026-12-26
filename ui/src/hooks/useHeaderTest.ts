import { useRef } from 'react';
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

/** Whether a self-test runs now, from both reads: whichever knows first says that it started, and once the header has said that it ended the
 * review card's older word for the same test no longer counts. */
export function useTestRuns(workspaceId: string, card: ReviewCard | undefined): boolean {
  const { open } = useHeaderTest(workspaceId);
  const review = testOpen(card);
  const said = useRef(false);   // the header has spoken of the test the review card still calls running
  if (open) said.current = true;
  else if (!review) said.current = false;
  return open || (review && !said.current);
}

/** The review card with the header's result while its own read is still the one from before the test ended, so no card says "being tested"
 * beside a header that has the result. `gates` belong to that older read, and come with the next one. */
export function useTestedCard(workspaceId: string, card: ReviewCard | undefined): ReviewCard | undefined {
  const runs = useTestRuns(workspaceId, card);
  const test = useAgentNext(workspaceId).data?.built?.test;
  return card && test && !runs && testOpen(card) ? { ...card, self_test: null, test, gates: null } : card;
}
