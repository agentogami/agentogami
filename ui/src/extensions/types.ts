// Studio extensions: what a build may add to Studio without changing its screens. The registry (index.ts) and the extension's
// words (messages.ts) are empty in this repository; a build that adds screens of its own replaces those two files at build
// time. Each screen renders what the registry holds, and nothing when it is empty. The server side of an extension plugs in
// through the `agentogami.services` entry points (agentogami/hosts/services.py, `host:` entries).
import type { ComponentType } from 'react';
import type { RouteObject } from 'react-router-dom';

/** Words an extension brings, per language code. A message key the extension uses must be here in English at least. */
export type ExtensionMessages = Partial<Record<string, Record<string, string>>>;

type Shown = {
  /** A React hook: false hides the item (the host lacks the feature, the person is not signed in). Called on every render of
   * the screen that shows the item, in registry order, so it follows the rules of hooks. Absent means always shown. An item for
   * the account's owner only hides for team builders with `useShown: () => useAuth().role !== 'builder'` (hooks/useAuth.ts); the
   * host answers a builder 403 `owner_only` on every server route the extension did not open to builders. */
  useShown?: () => boolean;
};

/** A link in the Account menu, next to Studio's own links. `label` is a message key. */
export type ExtensionMenuItem = Shown & { id: string; to: string; label: string };

/** A sub-tab of Usage & Billing, after Studio's own Overview. `label` is a message key. */
export type ExtensionUsageTab = Shown & { id: string; label: string; Panel: ComponentType };

export type StudioExtensions = {
  /** Extra pages under Studio's frame (children of the root route). */
  routes: readonly RouteObject[];
  menuItems: readonly ExtensionMenuItem[];
  usageTabs: readonly ExtensionUsageTab[];
};

/** The items whose `useShown` says yes. The registry is fixed when Studio is built, so the same hooks run in the same order. */
export function useShownItems<T extends Shown>(items: readonly T[]): T[] {
  const shown: T[] = [];
  for (const item of items) if (item.useShown ? item.useShown() : true) shown.push(item);
  return shown;
}
