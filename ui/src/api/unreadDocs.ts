import { unreadDocsPrefix } from './client';

/** The documents a design message handed over with "Add to my agent's knowledge" ticked, remembered for the run that carried them, so the page can tell
 * which of them the designer has NOT read: those whose source is not in the knowledge index (GET /designer/knowledge is the truth; the live steps of the
 * run are not, a missed frame or a refused read would lie). A document is matched by its source id, never by name: the host stores a long name cut to
 * 120 characters and two documents may share one name. For a document the host's source id is sha256(workspace + "\n" + "document:" + artifact ref)
 * (`capabilities/knowledge/store.py selected_source_id`), so the page knows it from the ref it uploaded.
 *
 * Kept in this tab's session storage, one key per workspace AND per person (`unreadKey`), like `sentMemory`: never shared, gone when the tab closes, and
 * wiped when the sign-in changes (client.ts forgets every `unreadDocsPrefix` key on an auth-revision change, sign-out included). After a reload in the
 * same tab the offer is derived again; in another tab or browser the page has no refs to select, so no offer. */
export type HeldDocument = { name: string; ref: string; /** '' when the page could not compute it: such a document is never offered. */ sourceId: string };
export type HeldDocuments = { runId: string; index: string; documents: readonly HeldDocument[] };

// FNV-1a, 32 bit: a label for the key (the token is already stored in clear in this browser), not a security boundary (as store/viewKey.ts).
function fingerprint(text: string): string {
  let hash = 0x811c9dc5;
  for (let index = 0; index < text.length; index++) hash = Math.imul(hash ^ text.charCodeAt(index), 0x01000193) >>> 0;
  return hash.toString(16);
}

/** `identity` is who the browser is for (the token, else the Google email, else ''): see hooks/useAuth.ts `authIdentity`. */
export const unreadKey = (workspaceId: string, identity: string): string => `${unreadDocsPrefix}${identity ? fingerprint(identity) : 'local'}:${workspaceId}`;

export async function documentSourceId(workspaceId: string, ref: string): Promise<string> {
  try {
    const hash = await crypto.subtle.digest('SHA-256', new TextEncoder().encode(`${workspaceId}\ndocument:${ref}`));
    return [...new Uint8Array(hash)].map(byte => byte.toString(16).padStart(2, '0')).join('');
  } catch { return ''; }   // no crypto.subtle (an insecure page): the page cannot tell, so it offers nothing
}

export function saveHeld(key: string, held: HeldDocuments | null): void {
  try { if (held) sessionStorage.setItem(key, JSON.stringify(held)); else sessionStorage.removeItem(key); } catch { /* optional */ }
}

export function loadHeld(key: string): HeldDocuments | null {
  try {
    const value = JSON.parse(sessionStorage.getItem(key) ?? 'null') as Partial<HeldDocuments> | null;
    return value && typeof value.runId === 'string' && typeof value.index === 'string' && Array.isArray(value.documents)
      && value.documents.every(item => item && typeof item.name === 'string' && typeof item.ref === 'string' && typeof item.sourceId === 'string') ? value as HeldDocuments : null;
  } catch { return null; }
}

/** The held documents whose source id the index does not hold as a document source (a document of unknown id is left out: no offer is better than a
 * button that re-reads, and pays again for, a document that was read). */
export function unreadOf(held: HeldDocuments, sources: readonly { kind: string; source_id: string }[]): HeldDocument[] {
  return held.documents.filter(item => item.sourceId !== '' && !sources.some(source => source.kind === 'document' && source.source_id === item.sourceId));
}
