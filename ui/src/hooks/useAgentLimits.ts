import { useQuery } from '@tanstack/react-query';
import { designerClient, type BuildRecord } from '../api/designerClient';
import { retryTransportOnce } from '../api/client';
import { useApiAuthRevision } from './useApiAuthRevision';

/** The spending limits of an agent as the person approved them: the newest approved build card in the designer's saved conversation
 * (the card is what the approval bound, so these are the limits of the build that is live). Strings as the card showed them
 * ("USD 5.00"); null where that card showed none (an agent built before the card carried it). Shares the conversation's own query,
 * so it costs no extra read. */
export function useAgentLimits(workspaceId: string): { perDay: string | null; perAnswer: string | null } {
  const revision = useApiAuthRevision();
  const history = useQuery({ queryKey: ['designer-history', revision, workspaceId], retry: retryTransportOnce,
    queryFn: ({ signal }) => designerClient.history(workspaceId, signal) });
  const approved = (history.data?.messages ?? []).flatMap(message => message.buildRecord ? [message.buildRecord] : [])
    .filter((record: BuildRecord) => record.decision === 'approved');
  const newest = approved.at(-1);
  return { perDay: newest?.perDayCap ?? null, perAnswer: newest?.perRunCap ?? null };
}
