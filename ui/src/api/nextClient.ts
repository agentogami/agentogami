import { requestJson } from './client';
import type { AgentNext } from './generated';

/** Studio redesign slice 6: where an agent stands, in one read (`GET /api/workspaces/{id}/next`): the review card's facts, the
 * live view's, the page choice, how many sources were read and the designer's latest run, as the host's records say them. The wire shape
 * is generated from the host's model; the strip's words and its display priority stay in `components/nextStep.ts`. */
export type { AgentNext } from './generated';

export function readNext(workspaceId: string, signal?: AbortSignal): Promise<AgentNext> {
  return requestJson<AgentNext>(`/api/workspaces/${encodeURIComponent(workspaceId)}/next`, { signal });
}
