import { useEffect, useState } from "react";
import type { MarkState } from "./BrandMark";

/**
 * Plays the logo's reveal once per visit for one place, e.g. useRevealOnce("landing") in the
 * landing page's top bar and useRevealOnce("login") on the login page. Each place has its own
 * flag in sessionStorage, so a visitor who sees both gets each reveal once, and route changes
 * never replay it. Returns "reveal" the first time and "static" afterwards (also when storage
 * is blocked). After the reveal the mark simply stays at its end state: nothing loops.
 *
 *   <Logo height={28} state={useRevealOnce("landing")} />
 */
export function useRevealOnce(place: string): MarkState {
  const key = `bm-reveal:${place}`;
  const [state] = useState<MarkState>(() => {
    try {
      return sessionStorage.getItem(key) ? "static" : "reveal";
    } catch {
      return "static";
    }
  });
  useEffect(() => {
    try {
      sessionStorage.setItem(key, "1");
    } catch {
      /* storage blocked: the reveal just won't be remembered */
    }
  }, [key]);
  return state;
}
