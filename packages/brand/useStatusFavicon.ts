import { useEffect, useRef } from "react";

/**
 * Background-tab signal. When `done` becomes true while the tab is hidden, the browser-tab icon
 * switches once to the "done" version (the agent part turns green). It switches back as soon as
 * the person returns to the tab. Nothing animates in the tab, by design.
 *
 * Needs <link rel="icon" href="/icon.svg" type="image/svg+xml"> in index.html.
 */
export function useStatusFavicon(done: boolean, { icon = "/icon.svg", doneIcon = "/icon-done.svg" } = {}) {
  useEffect(() => {
    const link = document.querySelector<HTMLLinkElement>('link[rel="icon"][type="image/svg+xml"]');
    if (!link) return;

    if (done && document.hidden) link.href = doneIcon;

    const onVisible = () => {
      if (!document.hidden) link.href = icon;
    };
    document.addEventListener("visibilitychange", onVisible);
    return () => document.removeEventListener("visibilitychange", onVisible);
  }, [done, icon, doneIcon]);
}

/* ---- Studio addition (brand.md 15.4): three static tab icons and a title prefix ---- */

export type TabStatus = "idle" | "done" | "attention";
export type TabStatusPrefixes = { done: string; attention: string };

/** The pure decision: which icon and title prefix a tab shows. Only a hidden tab with something to say changes; "attention" (the brain waits
 * for the person) wins over "done". "Done" is said once (brand.md 12): after the person has seen the tab while done (`doneSeen`), it is idle. */
export function tabStatusView(status: TabStatus, hidden: boolean, prefixes: TabStatusPrefixes, doneSeen = false, icons = { idle: "/icon.svg", done: "/icon-done.svg", attention: "/icon-attention.svg" }) {
  if (!hidden || status === "idle" || (status === "done" && doneSeen)) return { icon: icons.idle, prefix: "" };
  return { icon: icons[status], prefix: prefixes[status] };
}

/**
 * Background-tab status for Studio (extends useStatusFavicon, which stays as the kit has it). While the tab is hidden and `status`
 * is "done" or "attention", the tab icon switches to icon-done.svg / icon-attention.svg and the title gets the translated prefix
 * ("Done · ", "Needs you · "). Both go back as soon as the person returns to the tab. Nothing animates.
 */
export function useTabStatus(status: TabStatus, prefixes: TabStatusPrefixes) {
  const { done, attention } = prefixes;
  // A visible tab while done means the person saw it: a later switch away does not say "Done" again (review finding 1).
  const doneSeen = useRef(false);
  useEffect(() => { if (status !== "done") doneSeen.current = false; }, [status]);
  useEffect(() => {
    const link = document.querySelector<HTMLLinkElement>('link[rel="icon"][type="image/svg+xml"]');
    const baseTitle = document.title;
    const sync = () => {
      if (status === "done" && !document.hidden) doneSeen.current = true;
      const view = tabStatusView(status, document.hidden, { done, attention }, doneSeen.current);
      if (link) link.href = view.icon;
      document.title = view.prefix + baseTitle;
    };
    sync();
    document.addEventListener("visibilitychange", sync);
    return () => {
      document.removeEventListener("visibilitychange", sync);
      if (link) link.href = "/icon.svg";
      document.title = baseTitle;
    };
  }, [status, done, attention]);
}
