import { useRef, useState } from 'react';
import { useQueryClient } from '@tanstack/react-query';
import { useNavigate } from 'react-router-dom';
import { getApiAuthRevision } from '../api/client';
import { homeClient } from '../api/homeClient';
import { isAuthFailure, openSignInEvent } from '../components/SignInNeeded';
import { useAuth } from './useAuth';

/** Creates a fresh agent workspace via `POST /api/workspaces` and opens its `Talk to Brain` screen in one click.
 * If the caller is not signed in, opens the Sign-In dialog instead of failing silently. */
export function useCreateAgent(authRevision: number) {
  const navigate = useNavigate();
  const cache = useQueryClient();
  const auth = useAuth();
  const [creating, setCreating] = useState(false);
  const inFlight = useRef(false);

  async function createNewAgent() {
    if (inFlight.current) return;
    if (auth.loaded && auth.google && !auth.signedIn) {
      window.dispatchEvent(new CustomEvent(openSignInEvent));
      return;
    }
    inFlight.current = true;
    setCreating(true);
    try {
      const created = await homeClient.create();
      if (authRevision !== getApiAuthRevision()) return;
      if (!/^ws_[0-9a-f]{12}$/.test(created.workspace_id)) return;
      await cache.invalidateQueries({ queryKey: ['agent-home'] });
      navigate(`/workspaces/${encodeURIComponent(created.workspace_id)}/agent/design`);
    } catch (reason) {
      if (authRevision !== getApiAuthRevision()) return;
      if (isAuthFailure(reason)) window.dispatchEvent(new CustomEvent(openSignInEvent));
      else navigate('/');
    } finally {
      inFlight.current = false;
      if (authRevision === getApiAuthRevision()) setCreating(false);
    }
  }

  return { createNewAgent, creating };
}
