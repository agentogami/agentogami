/** 05.26: the host owns evidence; this transport adds no display authority. */
import { getApiAuthRevision, requestJson } from './client';
import type { Blueprint } from './generated';

export const blueprintRefreshEvent = 'agentogami:blueprint-refresh';
export function notifyBlueprintChanged(): void {
  window.dispatchEvent(new Event(blueprintRefreshEvent));
}

/** The client approved a build (an acknowledged decision on the build card). The host commits it a moment later. */
export const buildDecidedEvent = 'agentogami:build-decided';
export function notifyBuildDecided(): void {
  window.dispatchEvent(new Event(buildDecidedEvent));
}

export async function readBlueprint(workspaceId: string, signal: AbortSignal): Promise<Blueprint> {
  const revision = getApiAuthRevision();
  const result = await requestJson<Blueprint>(`/api/workspaces/${encodeURIComponent(workspaceId)}/blueprint`,
    { signal, cache: 'no-store' });
  if (signal.aborted || revision !== getApiAuthRevision()) throw new DOMException('Obsolete blueprint', 'AbortError');
  if (!Array.isArray(result.tiles) || result.tiles.length !== 6 || typeof result.fingerprint !== 'string') {
    throw new Error('Blueprint evidence unavailable');
  }
  return result;
}
