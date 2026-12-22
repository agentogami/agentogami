// Studio extensions: what a build may add to Studio without changing its screens. The registry (index.ts) and the extension's
// words (messages.ts) are empty in this repository; a build that adds screens of its own replaces those two files at build
// time. Each screen renders what the registry holds, and nothing when it is empty. The server side of an extension plugs in
// through the `agentogami.services` entry points (agentogami/hosts/services.py, `host:` entries).
import type { ComponentType } from 'react';
import type { LucideIcon } from 'lucide-react';
import type { RouteObject } from 'react-router-dom';

/** The words of one language: message key to text. */
export type ExtensionWords = Record<string, string>;

/** Words an extension brings, per language code. A message key the extension uses must be here in English at least. English is an
 * object (it is in the main bundle). Any other language may be a loader, `() => import('./messages.es.json')` wrapped to return the
 * words, so that language is its own chunk, fetched only when the person chooses it, as Studio's own languages are. */
export type ExtensionMessages = Partial<Record<string, ExtensionWords | (() => Promise<ExtensionWords>)>>;

type Shown = {
  /** A React hook: false hides the item (the host lacks the feature, the person is not signed in); undefined hides it too and says
   * the answer is not known yet (a page addressed to it waits instead of saying "not found"). Called on every render of the screen
   * that shows the item, in registry order, so it follows the rules of hooks. Absent means always shown. An item for the account's
   * owner only hides for team builders with `useShown: () => useAuth().role !== 'builder'` (hooks/useAuth.ts); the host answers a
   * builder 403 `owner_only` on every server route the extension did not open to builders (`team_roles.allow_builders`). */
  useShown?: () => boolean | undefined;
};

/** A link in the Account menu, next to Studio's own links. `label` is a message key. */
export type ExtensionMenuItem = Shown & { id: string; to: string; label: string };

/** A sub-tab of Usage & Billing, after Studio's own Overview. `label` is a message key. */
export type ExtensionUsageTab = Shown & { id: string; label: string; Panel: ComponentType };

/** A section of the admin area, after Studio's own, at `/admin/<id>`. `label` and `subtitle` are message keys. The Panel is
 * given the path's next part (`/admin/<id>/<tab>`) and handles it itself (a redirect to its first tab, say). */
export type ExtensionAdminSection = Shown & { id: string; label: string; subtitle: string; icon: LucideIcon; Panel: ComponentType<{ tab?: string }> };

export type StudioExtensions = {
  /** Extra pages under Studio's frame (children of the root route). */
  routes: readonly RouteObject[];
  menuItems: readonly ExtensionMenuItem[];
  usageTabs: readonly ExtensionUsageTab[];
  /** Parts rendered once in Studio's frame, on every page and for everyone (a team member too): a dialog that waits for an
   * event, a listener that renders nothing. Each decides itself when to show and for whom. */
  shell?: readonly ComponentType[];
  /** Small parts beside the send button of the brain's box on Home (a balance chip, say). */
  homeChips?: readonly ComponentType[];
  adminSections?: readonly ExtensionAdminSection[];
  /** The breadcrumb's name (a message key) of each of the build's own pages, by path. */
  crumbs?: Readonly<Record<string, string>>;
  /** No longer read: Studio has no billing screens of its own, so a build that brings them has nothing to replace. Kept so a
   * registry that still sets it type-checks. */
  billing?: boolean;
};

/** Each item's `useShown` answer in registry order (true for an item without one). The registry is fixed when Studio is built, so
 * the same hooks run in the same order. */
export function useShownStates<T extends Shown>(items: readonly T[]): (boolean | undefined)[] {
  const states: (boolean | undefined)[] = [];
  for (const item of items) states.push(item.useShown ? item.useShown() : true);
  return states;
}

/** The items whose `useShown` says yes. */
export function useShownItems<T extends Shown>(items: readonly T[]): T[] {
  const states = useShownStates(items);
  return items.filter((_, index) => states[index] === true);
}
