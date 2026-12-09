import { useCallback, useSyncExternalStore } from 'react';
import { subscribeAuthSession } from '../api/client';
import { authIdentity } from '../hooks/useAuth';
import { useOperatorAccess } from '../api/operatorClient';
import { viewStorageKey, viewStoragePrefix } from './viewKey';

/** 05.27 / Simple or Advanced. A view changes what is SHOWN and nothing else: no tool, approval, route or
 * permission anywhere reads this. Ported with changes from hermes-agent apps/desktop/src/store/interface-mode.ts
 * (L9-30: a mode shadows display preferences and never changes what the app can do). Here the choice is one
 * string per viewer in browser storage, and the operator scope only picks the starting value.
 *
 * Per viewer: the key carries a short fingerprint of the sign-in token (which this browser already stores in
 * clear), so a second person signing in on the same browser does not inherit the first person's choice.
 * Storage may be missing or blocked (private window, preview): then the choice lives in memory for this page. */
export type ViewMode = 'simple' | 'advanced';

const memory = new Map<string, ViewMode>();
const listeners = new Set<() => void>();

function storageKey(): string {
  return viewStorageKey(authIdentity()); // the token, else the Google email, else one key for this page
}

/** The viewer's own choice, or '' when they have not made one. */
function chosen(): ViewMode | '' {
  const key = storageKey();
  try {
    const value = localStorage.getItem(key);
    if (value === 'simple' || value === 'advanced') return value;
  } catch { /* Fall through to this page's memory. */ }
  return memory.get(key) ?? '';
}

function subscribe(listener: () => void): () => void {
  listeners.add(listener);
  const storage = (event: StorageEvent) => { if (event.key === null || event.key.startsWith(viewStoragePrefix) || event.key === 'agentogami_token') listener(); };
  window.addEventListener('storage', storage);
  const unsubscribeSession = subscribeAuthSession(listener); // the Google email, once the host answers, picks the person's own key
  return () => { listeners.delete(listener); window.removeEventListener('storage', storage); unsubscribeSession(); };
}

export function useViewMode() {
  const choice = useSyncExternalStore(subscribe, chosen, (): ViewMode | '' => '');
  const operator = useOperatorAccess();
  const setMode = useCallback((mode: ViewMode) => {
    const key = storageKey();
    memory.set(key, mode);
    try { localStorage.setItem(key, mode); } catch { /* The in-memory choice still applies. */ }
    listeners.forEach(listener => listener());
  }, []);
  // Adaptive Proposal 2 unifies Simple and Developer surfaces via the Origami Sheet ("Code & MCP") and /advanced/* routes,
  // so operators and clients alike start in the clean default view unless an explicit 'advanced' mode was stored.
  const mode: ViewMode = choice === '' ? 'simple' : choice;
  return { mode, advanced: mode === 'advanced', setMode, settled: choice !== '' || !operator.isPending };
}
