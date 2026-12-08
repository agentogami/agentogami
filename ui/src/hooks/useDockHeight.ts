import { useEffect, type RefObject } from 'react';

/** REVIEW.md Phase B, B2 and its review. A message box that sticks to the bottom of what scrolls hides whatever else sticks there (an
 * approval card's decision row) and any focused control under it. This keeps the box's measured height in `--dock-h` on the nearest
 * ancestor matching each of `owners`, so the CSS can leave exactly that much room (sticky offsets, scroll padding). It is set from script
 * because the height changes (a longer notice, a larger text size). */
export function useDockHeight(dock: RefObject<HTMLElement>, owners: readonly string[]) {
  useEffect(() => {
    const element = dock.current;
    const roots = element ? owners.map(owner => element.closest<HTMLElement>(owner)).filter((root): root is HTMLElement => root !== null) : [];
    if (!element || roots.length === 0 || typeof ResizeObserver !== 'function') return;
    const observer = new ResizeObserver(() => {
      const height = `${Math.ceil(element.getBoundingClientRect().height)}px`;
      for (const root of roots) root.style.setProperty('--dock-h', height);
    });
    observer.observe(element);
    return () => { observer.disconnect(); for (const root of roots) root.style.removeProperty('--dock-h'); };
  }, [dock, owners]);
}
