import { getApiToken, requestJson } from './client';
import type { ResolveBody, TryOutBody, UnknownOperation, WorkspaceRunResult } from './generated';

// Product status is currently a dictionary host response. Extract only display
// metadata; neither this record nor an agent URL supplies admission authority.
export type WorkspaceDisplay = Readonly<Record<string, unknown>>;
export const kernelRunClient = {
  workspaces: (signal?: AbortSignal) => requestJson<{ workspaces: WorkspaceDisplay[] }>('/api/workspaces', { signal }),
  workspace: (id: string, signal?: AbortSignal) => requestJson<WorkspaceDisplay>(`/api/workspaces/${encodeURIComponent(id)}/status`, { signal }),
  start: (id: string, body: TryOutBody, signal?: AbortSignal) => requestJson<{ run_id: string }>(
    `/api/workspaces/${encodeURIComponent(id)}/agent/runs`, { method: 'POST', body: JSON.stringify(body), signal }),
  result: (workspaceId: string, id: string, signal?: AbortSignal) => requestJson<WorkspaceRunResult>(
    `/api/workspaces/${encodeURIComponent(workspaceId)}/agent/runs/${encodeURIComponent(id)}`, { signal }),
  cancel: (id: string) => requestJson<unknown>(`/api/runs/${encodeURIComponent(id)}/cancel`, { method: 'POST', body: '{}' }),
  /** M5: an interrupted run (the host restarted, a lease ran out) goes on from where it stopped. 202 `{run_id}`; the same run. */
  resume: (id: string) => requestJson<{ run_id: string }>(`/api/runs/${encodeURIComponent(id)}/resume`, { method: 'POST', body: '{}' }),
  /** a run's writes whose outcome is unknown: what was tried and where, with the digest an answer must name. */
  unknown: (id: string, signal?: AbortSignal) => requestJson<UnknownOperation[]>(`/api/runs/${encodeURIComponent(id)}/unknown`, { signal }),
  /** the person's answer to one of them; it records what happened and sends nothing again. */
  resolve: (opId: string, body: ResolveBody) => requestJson<UnknownOperation>(
    `/api/operations/${encodeURIComponent(opId)}/resolve`, { method: 'POST', body: JSON.stringify(body) }),
};

/** Native EventSource owns framing. 02.24 permits query auth on this route only;
 * the URL and its bearer are never displayed, persisted or logged. */
export function runEventSource(id: string, afterSeq: number): EventSource {
  const query = new URLSearchParams({ after_seq: String(afterSeq) });
  const token = getApiToken();
  if (token) query.set('access_token', token);
  return new EventSource(`/api/runs/${encodeURIComponent(id)}/events?${query}`);
}
