/** Pre-sign-in draft persistence across both in-page token sign-in (remounting AuthSession) and full-page Google OAuth redirects
 * (`window.location.assign`). Stored in `sessionStorage` (scoped to this tab only, 30-minute TTL, cleared as soon as the screen
 * mounts signed-in or the user leaves the screen without signing in), with an in-memory fallback when browser storage is blocked. */
const PREFIX = 'agentogami:signin-draft:';
const TTL_MS = 30 * 60_000;
const carried = new Map<string, { text: string; at: number }>();

export function carryDraft(screen: string, text: string): void {
  const entry = { text, at: Date.now() };
  carried.set(screen, entry);
  try {
    if (text.trim()) sessionStorage.setItem(`${PREFIX}${screen}`, JSON.stringify(entry));
    else sessionStorage.removeItem(`${PREFIX}${screen}`);
  } catch { /* In-memory map still carries the draft for in-page token sign-in. */ }
}

export function carriedDraft(screen: string): string | undefined {
  const now = Date.now();
  try {
    const raw = sessionStorage.getItem(`${PREFIX}${screen}`);
    if (raw) {
      const parsed = JSON.parse(raw) as { text?: unknown; at?: unknown };
      if (typeof parsed.text === 'string' && typeof parsed.at === 'number' && now - parsed.at < TTL_MS) return parsed.text;
      sessionStorage.removeItem(`${PREFIX}${screen}`);
    }
  } catch { /* Fall back to memory. */ }
  const mem = carried.get(screen);
  if (!mem) return undefined;
  if (now - mem.at >= TTL_MS) { carried.delete(screen); return undefined; }
  return mem.text;
}

export function dropCarriedDraft(screen: string): void {
  carried.delete(screen);
  try { sessionStorage.removeItem(`${PREFIX}${screen}`); } catch { /* Storage optional. */ }
}
