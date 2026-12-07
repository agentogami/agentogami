import { requestWithAuth } from './client';

//  item 10 S10: the owner's workspace deletion. Both answers are plain JSON from hosts/workspace_deletion.py; they are
// not model-catalogued, so the shapes live here. Nothing is reported as deleted before the host says `erased`.
export type DeletionRefusal = { custodian: string; reason: string; busy: string[]; residue: string[]; shared: string[] };
export type DeletionPreview = {
  workspace_id: string;
  state: 'active' | 'retiring' | 'erased';
  can_delete: boolean;
  resumable: boolean;
  /** Only on a decided or erased deletion: false when something was kept. */
  complete?: boolean;
  erase: Record<string, { members?: number } & Record<string, number>>;
  kept: Record<string, string[]>;
  residue: Record<string, string[]>;
  refusals: DeletionRefusal[];
  notice: string;
};
export type DeletionReceipt = {
  workspace_id: string; state: 'erased'; complete: boolean; kept: Record<string, string[]>;
  kept_counts: Record<string, number>; notice: string;
};
export type DeletionOutcome =
  | { kind: 'erased'; receipt: DeletionReceipt }
  | { kind: 'refused'; refusals: DeletionRefusal[]; notice: string }
  | { kind: 'unfinished'; state: string; notice: string }
  | { kind: 'running'; notice: string }
  | { kind: 'unavailable'; notice: string }
  | { kind: 'denied'; status: number };

const path = (workspaceId: string) => `/api/workspaces/${encodeURIComponent(workspaceId)}`;
const text = (value: unknown): string => typeof value === 'string' ? value : '';

function shaped(value: unknown): value is DeletionPreview {
  const body = value as DeletionPreview | null;
  return !!body && typeof body === 'object' && typeof body.state === 'string' && typeof body.can_delete === 'boolean'
    && !!body.erase && typeof body.erase === 'object' && !!body.kept && !!body.residue && Array.isArray(body.refusals);
}

/** What deleting would do. Writes nothing. Throws when the answer is not the host's preview. */
export async function previewDeletion(workspaceId: string, signal?: AbortSignal): Promise<DeletionPreview> {
  const response = await requestWithAuth(`${path(workspaceId)}/deletion`, { signal, cache: 'no-store' });
  const body = await response.json().catch(() => undefined);
  if (response.status === 503 && body?.error === 'deletion_unavailable') throw new DeletionUnavailable();
  if (!response.ok || !shaped(body)) throw new Error(`HTTP ${response.status}: the deletion preview is unavailable`);
  return body;
}

/** Delete the workspace. A 200 is `erased` and nothing else; every other answer is a named outcome. */
export async function deleteWorkspace(workspaceId: string, signal?: AbortSignal): Promise<DeletionOutcome> {
  const response = await requestWithAuth(path(workspaceId), { method: 'DELETE', signal, cache: 'no-store' });
  const body = await response.json().catch(() => undefined);
  const notice = text(body?.notice);
  if (response.status === 200 && body?.state === 'erased') return { kind: 'erased', receipt: body as DeletionReceipt };
  if (response.status === 409 && body?.error === 'deletion_refused' && Array.isArray(body.refusals)) {
    return { kind: 'refused', refusals: body.refusals as DeletionRefusal[], notice };
  }
  if (response.status === 409 && body?.error === 'deletion_running') return { kind: 'running', notice };
  if (response.status === 503 && body?.error === 'deletion_unavailable') return { kind: 'unavailable', notice };
  if (response.status === 503 && (body?.error === 'deletion_incomplete' || body?.error === 'deletion_unknown')) {
    return { kind: 'unfinished', state: text(body.state), notice };
  }
  if (response.status === 401 || response.status === 403 || response.status === 404) return { kind: 'denied', status: response.status };
  throw new Error(`HTTP ${response.status}: the deletion did not finish`);
}

export class DeletionUnavailable extends Error {
  constructor() { super('This deployment cannot delete a workspace.'); }
}
