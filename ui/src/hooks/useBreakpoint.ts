import { useSyncExternalStore } from 'react';

/** REVIEW.md Phase B / RESEARCH 5.6: phone is narrower than 600 px, tablet is 600 to 1023, desktop is 1024 and wider. The CSS uses the same
 * numbers (`max-width: 599.98px`, `min-width: 1024px`); this hook is for the few things only script can decide (which role a panel has,
 * what stays open). A browser with no `matchMedia` is treated as a desktop. */
export type Breakpoint = 'phone' | 'tablet' | 'desktop';
const phoneQuery = '(max-width: 599.98px)';
const tabletQuery = '(min-width: 600px) and (max-width: 1023.98px)';

function read(): Breakpoint {
  if (typeof window === 'undefined' || typeof window.matchMedia !== 'function') return 'desktop';
  return window.matchMedia(phoneQuery).matches ? 'phone' : window.matchMedia(tabletQuery).matches ? 'tablet' : 'desktop';
}
function subscribe(notify: () => void): () => void {
  if (typeof window === 'undefined' || typeof window.matchMedia !== 'function') return () => undefined;
  const lists = [window.matchMedia(phoneQuery), window.matchMedia(tabletQuery)];
  for (const list of lists) list.addEventListener('change', notify);
  return () => { for (const list of lists) list.removeEventListener('change', notify); };
}
export function useBreakpoint(): Breakpoint { return useSyncExternalStore(subscribe, read, () => 'desktop'); }
