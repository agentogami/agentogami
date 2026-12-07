/** 05.54: the host owns every number and name; this transport adds no display authority. */
import { getApiAuthRevision, requestJson } from './client';
import type { QualityStarters, QualityView } from './generated';

const base = (workspaceId: string) => `/api/workspaces/${encodeURIComponent(workspaceId)}/quality`;

export async function readQuality(workspaceId: string, signal: AbortSignal): Promise<QualityView> {
  const revision = getApiAuthRevision();
  const result = await requestJson<QualityView>(base(workspaceId), { signal, cache: 'no-store' });
  if (signal.aborted || revision !== getApiAuthRevision()) throw new DOMException('Obsolete quality report', 'AbortError');
  if (!result || typeof result !== 'object' || !('report' in result) || !result.coverage || !Array.isArray(result.coverage.untested_tiles)
    || (result.report !== null && (typeof result.report !== 'object' || !result.report.totals))) throw new Error('Quality evidence unavailable');
  return result;
}

export async function readStarters(workspaceId: string, signal: AbortSignal): Promise<QualityStarters> {
  const revision = getApiAuthRevision();
  const result = await requestJson<QualityStarters>(`${base(workspaceId)}/starters`, { signal, cache: 'no-store' });
  if (signal.aborted || revision !== getApiAuthRevision()) throw new DOMException('Obsolete starters', 'AbortError');
  if (!result || !Array.isArray(result.questions)) throw new Error('Starter questions unavailable');
  return result;
}

/**  / the client's own "Run the self-test again" (`POST /quality/evaluations`, `{request_id}`, 202 `{evaluation_id}`). The brain may not
 * re-run a finished self-test of the same build, so this button is the only way. The same `requestId` answers the same evaluation (or the same
 * refusal): a retry of one press reuses it. A refusal (409, 403) is an `ApiFixError` carrying the host's own sentence. */
export async function startEvaluation(workspaceId: string, requestId: string): Promise<string> {
  const revision = getApiAuthRevision();
  const result = await requestJson<{ evaluation_id?: unknown }>(`${base(workspaceId)}/evaluations`,
    { method: 'POST', body: JSON.stringify({ request_id: requestId }), cache: 'no-store' });
  if (revision !== getApiAuthRevision()) throw new DOMException('Obsolete self-test start', 'AbortError');
  if (typeof result?.evaluation_id !== 'string' || !result.evaluation_id) throw new Error('The self-test start was not confirmed.');
  return result.evaluation_id;
}
