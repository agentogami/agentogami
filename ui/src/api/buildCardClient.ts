/** after the client changes who the agent serves or what it does alone, the build approval is bound to the old choice.
 * The host prepares it again (`POST /api/workspaces/{ws}/composition/build-card/refresh`, no body): the SAME approval gets
 * the next revision and the new description, so the old revision is refused at `POST /api/approvals/{id}` and the old card can
 * no longer be approved. 404: no card is waiting. 409: the card changed, the design no longer matches or is already built, or
 * the setup cannot be built. This is the ONE place that names that route. */
import { getApiAuthRevision, requestJson } from './client';

export type RefreshedBuildCard = {
  approval_id: string; revision: number; description: string; build_manifest_hash: string; refreshed: boolean;
};

export async function refreshBuildApproval(workspaceId: string): Promise<RefreshedBuildCard> {
  const revision = getApiAuthRevision();
  const result = await requestJson<unknown>(`/api/workspaces/${encodeURIComponent(workspaceId)}/composition/build-card/refresh`,
    { method: 'POST', cache: 'no-store' });
  const value = result as Partial<RefreshedBuildCard> | null;
  // A reply for another sign-in, or one that is not the host's shape, is never shown.
  if (revision !== getApiAuthRevision()) throw new DOMException('Obsolete build card', 'AbortError');
  if (value === null || typeof value !== 'object' || typeof value.approval_id !== 'string' || !Number.isInteger(value.revision)
    || typeof value.description !== 'string' || typeof value.refreshed !== 'boolean') throw new Error('The build card could not be read');
  return value as RefreshedBuildCard;
}
