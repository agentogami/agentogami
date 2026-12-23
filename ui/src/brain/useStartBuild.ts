import { useEffect, useRef, useState } from 'react';
import { useNavigate } from 'react-router-dom';
import { api, ApiFixError, getApiAuthRevision } from '../api/client';
import { homeClient } from '../api/homeClient';
import { designerClient } from '../api/designerClient';
import { rememberSent } from '../api/sentMemory';
import { rememberBrief } from './startBrief';
import type { StartBody } from '../api/generated';
import { isAuthFailure } from '../components/SignInNeeded';
import { answeredByPaymentDialog } from '../components/paymentRefusal';

/** Studio redesign slice 7 (plan section 2.1, "Start building (Home)"): the brain's `start_build` card at Home. The person's click
 * on it is the ONLY thing in Studio that creates an agent: it creates the workspace (`POST /api/workspaces`), sends the card's brief as
 * the person's first message in that agent's own conversation (the designer's run, the same start the old `/new` page made on Send) and
 * opens Talk on that run. Rendering a card, a typed message and the brain's own turn create nothing.
 *
 * Moved from the old `/new` page (AgentsHome, BF.6) with its guarantees: one attempt per card keeps its exact input and request key, so a
 * retry never starts a second run (I10); a creation whose outcome is unknown is never retried blindly (it could make a second agent), the
 * person chooses the agent to send the brief to instead (`recover`); a refused or missing sign-in says so and creates nothing more. */
type Attempt = { key: string; body: StartBody; typed: string; workspaceId: string | null; sessionId: string | null; creationUnknown: boolean };
export type BuildProblem = 'create' | 'start' | 'refused' | 'signin';

const STARTED = 'agentogami.startBuild.';
/** The agent a card already made, in this browser (a per-viewer convenience: an old card then opens that agent instead of making another). */
export function startedAgent(key: string): string | null {
  try { const value = localStorage.getItem(STARTED + key); return value && /^ws_[0-9a-f]{12}$/.test(value) ? value : null; } catch { return null; }
}
function rememberStarted(key: string, workspaceId: string) {
  try { localStorage.setItem(STARTED + key, workspaceId); } catch { /* optional: the card stays a button */ }
}
export const talkPath = (workspaceId: string) => `/workspaces/${encodeURIComponent(workspaceId)}/agent/design`;

export type StartBuild = {
  /** Create the agent from the card `key` (message id and place) and send `brief` as the person's first message there. */
  start: (key: string, brief: string, typed?: string) => void;
  /** Send the same attempt again (same input, same request key) after an unconfirmed start. */
  retry: () => void;
  /** After a creation whose outcome is unknown: send the brief to an agent the person chose. */
  recover: (workspaceId: string) => void;
  busyKey: string;
  problem: { key: string; kind: BuildProblem } | null;
  recovering: boolean;
  started: (key: string) => string | null;
};

export function useStartBuild(revision: number, onCreatedUnknown: () => void): StartBuild {
  const navigate = useNavigate();
  const [busyKey, setBusyKey] = useState('');
  const [problem, setProblem] = useState<{ key: string; kind: BuildProblem } | null>(null);
  const [recovering, setRecovering] = useState(false);
  const [, setMade] = useState(0);   // a card that made its agent redraws as "Open this agent"
  const attempt = useRef<Attempt | null>(null);
  const inFlight = useRef(false);
  const alive = useRef(true);
  useEffect(() => { alive.current = true; return () => { alive.current = false; }; }, []);
  const current = () => alive.current && revision === getApiAuthRevision();

  async function transmit(message: Attempt) {
    if (inFlight.current || message.creationUnknown) return;
    inFlight.current = true; setBusyKey(message.key); setProblem(null);
    try {
      if (!message.workspaceId) {
        try {
          const created = await homeClient.create();
          if (!current()) return;
          if (!/^ws_[0-9a-f]{12}$/.test(created.workspace_id)) throw new Error('Unconfirmed creation');
          message.workspaceId = created.workspace_id;
          message.sessionId = `brain:${created.workspace_id}`;
          rememberStarted(message.key, created.workspace_id);
          setMade(value => value + 1);
        } catch (failure) {
          if (!current()) return;
          if (isAuthFailure(failure)) { attempt.current = null; setProblem({ key: message.key, kind: 'signin' }); }
          else if (failure instanceof ApiFixError && [403, 413, 415, 422].includes(failure.status)) {
            attempt.current = null; setProblem({ key: message.key, kind: 'refused' });
          } else {
            message.creationUnknown = true; setRecovering(true); setProblem({ key: message.key, kind: 'create' }); onCreatedUnknown();
          }
          return;
        }
      }
      if (!message.sessionId) {   // recovery into an agent the person chose: its current conversation, resolved once
        const history = await designerClient.history(message.workspaceId);
        if (!current()) return;
        message.sessionId = history.sessionId;
      }
      rememberBrief(message.workspaceId, { brief: message.body.input, typed: message.typed });   // Talk shows the person's words as theirs
      const mode = await api.sessionMode(message.workspaceId, message.sessionId);
      if (!current()) return;
      if (mode.session_id !== message.sessionId) throw new Error('Mode unavailable');
      const admitted = await designerClient.start(message.sessionId, message.body);
      if (!current()) return;
      if (typeof admitted.run_id !== 'string' || !admitted.run_id) throw new Error('Unconfirmed admission');
      attempt.current = null;
      rememberSent(admitted.run_id, message.body.input);   // D9: Talk shows this first message at once
      navigate(`${talkPath(message.workspaceId)}?brain_run=${encodeURIComponent(admitted.run_id)}`);
    } catch (failure) {
      // 402: the payment dialog has the server's sentence; the card stays pressable and sends the same attempt again.
      if (current() && !answeredByPaymentDialog(failure)) setProblem({ key: message.key, kind: 'start' });
    } finally { inFlight.current = false; if (current()) setBusyKey(''); }
  }

  function start(key: string, brief: string, typed = '') {
    if (inFlight.current || recovering || !brief.trim()) return;
    // The same card pressed again after an unconfirmed start sends the same attempt (same workspace, same request key).
    if (attempt.current?.key === key) { void transmit(attempt.current); return; }
    // The brief is the Brain's text (`platform_text`), never the person's words, unless it is exactly what they typed
    attempt.current = { key, body: { input: brief, ...(typed.trim() === brief.trim() ? {} : { platform_text: brief }), request_key: crypto.randomUUID() }, typed, workspaceId: null, sessionId: null, creationUnknown: false };
    void transmit(attempt.current);
  }
  function retry() { if (attempt.current && !inFlight.current) void transmit(attempt.current); }
  function recover(workspaceId: string) {
    const held = attempt.current;
    if (inFlight.current || !held?.creationUnknown) return;
    held.workspaceId = workspaceId; held.sessionId = null; held.creationUnknown = false;
    rememberStarted(held.key, workspaceId);
    setRecovering(false);
    void transmit(held);
  }
  return { start, retry, recover, busyKey, problem, recovering, started: startedAgent };
}
