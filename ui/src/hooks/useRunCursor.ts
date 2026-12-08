import { useContext } from 'react';
import { UNSAFE_DataRouterContext } from 'react-router-dom';
import { getApiAuthRevision } from '../api/client';
import { useApiAuthRevision } from './useApiAuthRevision';

/** 05.25: persistent conversations share the current route's run cursors. */
export function useRunCursor() {
  const context = useContext(UNSAFE_DataRouterContext);
  const authRevision = useApiAuthRevision();
  if (!context) throw new Error('Run cursors require the configured data router.');
  const { router } = context;
  return (parameter: string, runId: string, options: { replace?: boolean; state?: Record<string, unknown> } = {}) => {
    if (authRevision !== getApiAuthRevision()) return;
    // Render refs lag when two ACKs settle in one task. The existing loader-free
    // data router commits state.location synchronously before notifying React.
    // Read that route-scoped authority at ACK time, including the prior ACK.
    const destination = router.state.location;
    const search = new URLSearchParams(destination.search);
    search.set(parameter, runId);
    void router.navigate({ pathname: destination.pathname, hash: destination.hash, search: search.toString() }, {
      replace: options.replace,
      state: options.state ? { ...destination.state, ...options.state } : destination.state,
    });
  };
}
