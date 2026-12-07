import type { Target } from './nextStep';

/** Studio redesign slices 2 and 3: the status strip and the "Needs you" dock jump to the card that decides; they never decide. A card that
 * waits for the person carries `data-card="<target>"`; a jump scrolls the newest such card into view, moves the keyboard focus to its first
 * enabled button (the click stays the person's) and marks it for a moment. Returns false when no such card is on the page. */
export function jumpToCard(target: Target): boolean {
  const cards = [...document.querySelectorAll<HTMLElement>(`[data-card="${target}"]`)].filter(card => card.offsetParent !== null || card.getClientRects().length > 0);
  const card = cards.at(-1);
  if (!card) return false;
  const reduce = window.matchMedia('(prefers-reduced-motion: reduce)').matches;
  card.scrollIntoView({ block: 'center', behavior: reduce ? 'auto' : 'smooth' });
  const focusable = card.querySelector<HTMLElement>('button:not([disabled]), a[href], input:not([disabled]), textarea:not([disabled])');
  if (focusable) focusable.focus({ preventScroll: true });
  else { card.tabIndex = -1; card.focus({ preventScroll: true }); }
  card.classList.remove('card-flash');
  void card.offsetWidth;   // restart the mark when the same card is jumped to twice
  card.classList.add('card-flash');
  window.setTimeout(() => card.classList.remove('card-flash'), 1600);
  return true;
}
