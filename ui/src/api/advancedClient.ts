/** 05.27 Advanced reads. The host owns every field; this transport adds no display authority and never writes. */
import { getApiAuthRevision, requestJson } from './client';
import type { BrainActivity, CaseList } from './generated';

async function checked<T>(path: string, signal: AbortSignal, valid: (value: T) => boolean, what: string): Promise<T> {
  const revision = getApiAuthRevision();
  const result = await requestJson<T>(path, { signal, cache: 'no-store' });
  if (signal.aborted || revision !== getApiAuthRevision()) throw new DOMException(`Obsolete ${what}`, 'AbortError');
  if (!result || typeof result !== 'object' || !valid(result)) throw new Error(`${what} unavailable`);
  return result;
}

const base = (workspaceId: string) => `/api/workspaces/${encodeURIComponent(workspaceId)}`;

export const readCases = (workspaceId: string, signal: AbortSignal) =>
  checked<CaseList>(`${base(workspaceId)}/quality/cases`, signal, value => Array.isArray(value.cases), 'The test questions');

export const readActivity = (workspaceId: string, signal: AbortSignal) =>
  checked<BrainActivity>(`${base(workspaceId)}/brain/activity`, signal, value => Array.isArray(value.steps), 'The activity');

/** The status route is a dictionary answer: keep only the gates and the stage. */
export type WorkspaceGates = { stage: string; gates: Record<string, { state: 'passed' | 'failed' }>; dirty: Record<string, boolean> };
export const readGates = (workspaceId: string, signal: AbortSignal) =>
  checked<WorkspaceGates>(`${base(workspaceId)}/status`, signal,
    value => typeof value.gates === 'object' && value.gates !== null, 'The readiness checks');
