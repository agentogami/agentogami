/** Owner report 2026-10-27: a message refused because the sign-in is missing or expired (401) is still in its box after the
 * person signs in. Signing in remounts the whole app (App.tsx, AuthSession), so a screen carries its draft here, in this page's
 * memory only (never stored, never sent, gone on reload), and only while it shows the sign-in notice: the notice going away, or
 * leaving the screen without signing in, drops it. The screen's box after that sign-in starts from it, over an address's own
 * starting text (/new?template=): it is what the person wrote last on that same page. */
const carried = new Map<string, string>();

export function carryDraft(screen: string, text: string): void { carried.set(screen, text); }
export function carriedDraft(screen: string): string | undefined { return carried.get(screen); }
export function dropCarriedDraft(screen: string): void { carried.delete(screen); }
