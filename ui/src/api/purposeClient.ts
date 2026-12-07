/** 05.37 / one human answer for the exact understanding the host displayed. */
import { ApiFixError, getApiAuthRevision, requestJson } from './client';
import { notifyBlueprintChanged } from './blueprintClient';
import type { PurposeDecision, PurposeState } from './generated';

const reference = /^sha256:[0-9a-f]{64}$/;
const retained = new Map<string, string>();
const storageKey = (workspaceId: string, subjectRef: string) => `agentogami:purpose:${workspaceId}:${subjectRef}`;

/** The request identity belongs to one displayed understanding. It is kept until a
 * confirmed answer returns, so a lost response or reload retries the SAME answer
 * (the host replays its completed ledger) instead of creating a second one. */
function requestIdentity(workspaceId: string, subjectRef: string): string {
  const key = storageKey(workspaceId, subjectRef);
  let value = retained.get(key);
  if (!value) {
    try { value = sessionStorage.getItem(key) ?? undefined; } catch { /* Storage is optional. */ }
  }
  if (!value || value.length > 200) value = `purpose-${crypto.randomUUID()}`;
  retained.set(key, value);
  try { sessionStorage.setItem(key, value); } catch { /* Storage is optional. */ }
  return value;
}
function releaseIdentity(workspaceId: string, subjectRef: string): void {
  const key = storageKey(workspaceId, subjectRef);
  retained.delete(key);
  try { sessionStorage.removeItem(key); } catch { /* Storage is optional. */ }
}

function valid(value: PurposeState, workspaceId: string): boolean {
  return !!value && typeof value === 'object' && value.workspace_id === workspaceId
    && typeof value.confirmed === 'boolean'
    && (value.understanding === null || typeof value.understanding === 'string')
    && (value.subject_ref === null || (typeof value.subject_ref === 'string' && reference.test(value.subject_ref)))
    && (value.understanding === null) === (value.subject_ref === null)
    && (value.event_id === null || typeof value.event_id === 'string')
    && value.confirmed === (value.event_id !== null);
}

export async function readPurpose(workspaceId: string, signal: AbortSignal): Promise<PurposeState> {
  const revision = getApiAuthRevision();
  const result = await requestJson<PurposeState>(`/api/workspaces/${encodeURIComponent(workspaceId)}/purpose`,
    { signal, cache: 'no-store' });
  // A late answer for another user or workspace is discarded, never displayed.
  if (signal.aborted || revision !== getApiAuthRevision()) throw new DOMException('Obsolete purpose', 'AbortError');
  if (!valid(result, workspaceId)) throw new Error('Purpose evidence unavailable');
  return result;
}

export async function confirmPurpose(workspaceId: string, subjectRef: string, signal?: AbortSignal): Promise<PurposeState> {
  const revision = getApiAuthRevision();
  const body: PurposeDecision = { subject_ref: subjectRef, request_id: requestIdentity(workspaceId, subjectRef) };
  try {
    const result = await requestJson<PurposeState>(`/api/workspaces/${encodeURIComponent(workspaceId)}/purpose`,
      { method: 'POST', body: JSON.stringify(body), signal, cache: 'no-store' });
    if (revision !== getApiAuthRevision()) throw new DOMException('Obsolete purpose', 'AbortError');
    if (!valid(result, workspaceId) || !result.confirmed || result.subject_ref !== subjectRef) {
      throw new Error('Confirmation was not recorded');
    }
    releaseIdentity(workspaceId, subjectRef);
    return result;
  } catch (reason) {
    // The host refused this meaning (changed purpose or reused identity): start fresh next time.
    if (reason instanceof ApiFixError && (reason.status === 409 || reason.status === 404 || reason.status === 403 || reason.status === 422)) {
      releaseIdentity(workspaceId, subjectRef);
    }
    throw reason;
  } finally { notifyBlueprintChanged(); }
}
