/** the agent's conversation tags, the client's own list (Settings). The host records it like the build audience
 * (`GET`/`PUT /api/workspaces/{ws}/composition/tags`, a revision the save must name) and the next build compiles it into the
 * agent, which then picks at most one per answer from it. A waiting build card is prepared again after a save
 * (`refreshBuildApproval`), as for a changed audience. */
import { getApiAuthRevision, requestJson } from './client';
import { refreshBuildApproval } from './buildCardClient';
import type { ConversationTagOut, ConversationTagsRecord } from './generated';

export type TagDraft = { id?: string; label: string; meaning: string };
export type { ConversationTagOut, ConversationTagsRecord };

const path = (workspaceId: string) => `/api/workspaces/${encodeURIComponent(workspaceId)}/composition/tags`;

function checked(value: unknown, revision: number): ConversationTagsRecord {
  if (revision !== getApiAuthRevision()) throw new DOMException('Obsolete tags', 'AbortError');
  const record = value as ConversationTagsRecord | null;
  if (!record || typeof record !== 'object' || !Array.isArray(record.tags) || !Number.isInteger(record.revision))
    throw new Error('The tags could not be read');
  return record;
}

export async function readTags(workspaceId: string, signal?: AbortSignal): Promise<ConversationTagsRecord> {
  const revision = getApiAuthRevision();
  return checked(await requestJson<unknown>(path(workspaceId), { signal, cache: 'no-store' }), revision);
}

/** Saves the whole list in its order (a tag without an id is new). A waiting build card is then prepared again; no card is fine. */
export async function saveTags(workspaceId: string, expectedRevision: number, tags: ReadonlyArray<TagDraft>): Promise<ConversationTagsRecord> {
  const revision = getApiAuthRevision();
  const body = { expected_revision: expectedRevision, tags: tags.map(tag => ({ ...(tag.id ? { id: tag.id } : {}), label: tag.label, meaning: tag.meaning })) };
  const saved = checked(await requestJson<unknown>(path(workspaceId), { method: 'PUT', body: JSON.stringify(body), cache: 'no-store' }), revision);
  try { await refreshBuildApproval(workspaceId); } catch { /* 404: no card is waiting; any other refusal is the card's own to show */ }
  return saved;
}

/** A tag's name for a row: its label when the list has it (marked removed when it was removed), else the bare id. */
export function tagName(tags: ReadonlyArray<ConversationTagOut>, id: string): { label: string; removed: boolean } {
  const found = tags.find(tag => tag.id === id);
  return found ? { label: found.label, removed: found.removed } : { label: id, removed: false };
}
