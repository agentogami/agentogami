import { useEffect, useRef, useState } from 'react';
import { useQueryClient } from '@tanstack/react-query';
import { api, getApiAuthRevision } from '../api/client';
import type { OriginalRunInput, StartBody, WorkspaceRunResult } from '../api/generated';
import { Button, ErrorState } from './ui/primitives';
import { hasMessage, useText } from '../i18n';
import { useHostText } from './hostPhrases';
import { useViewMode } from '../store/viewMode';

export type WorkRequest = { sessionId: string; body: StartBody; origin: 'explicit-work' };
export type WorkControls = {
  disabled: boolean; canStart: () => boolean;
  onBusy: (busy: boolean) => void; onSubmit: (request: WorkRequest) => Promise<void>;
  /**  (proof round 2, bug 6): the inline try in Talk runs the person's own message again in Work mode by itself, once, in the Simple
   * view: the person never chose a mode, and the try reaches no customer. Elsewhere the switch stays the person's click. */
  auto?: boolean;
};

export function requiredWork(result: WorkspaceRunResult): string | null {
  const data = result.output;
  if (result.status !== 'completed' || !data || typeof data !== 'object' || Array.isArray(data)
    || Object.keys(data).length !== 1 || !('required_capability' in data)
    || typeof data.required_capability !== 'string' || !/^[a-z][a-z0-9_-]{0,63}$/.test(data.required_capability)) return null;
  return data.required_capability;
}

export function keptWorkInput(result: WorkspaceRunResult, sessionId: string): OriginalRunInput | null {
  const original = result.original_request;
  if (!requiredWork(result) || !original || original.run_id !== result.run_id || original.session_id !== sessionId
    || original.mode !== 'chat' || typeof original.input !== 'string' || original.input.length === 0
    || !Array.isArray(original.attachment_refs) || original.attachment_refs.length > 8
    || original.attachment_refs.some(ref => typeof ref !== 'string' || !/^[0-9a-f]{32}$/.test(ref))) return null;
  return original;
}

/** Ported from opencode@aec0b9a packages/opencode/src/tool/plan.ts:PlanExitTool with changes (15-85): one explicit
 * action.  keeps the actual user input; never synthesize an approval turn.
 * Hermes@0a374d167 tools/approval.py:resolve_gateway_approval (139-173) locks the decision once.
 */
export function SwitchToWork({ original, capability, workspaceId, authRevision, disabled, canStart, onBusy, onSubmit, auto = false }: WorkControls & {
  original: OriginalRunInput; capability: string; workspaceId: string; authRevision: number;
}) {
  const cache = useQueryClient();
  const t = useText();
  const host = useHostText();
  const { advanced } = useViewMode();
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const inFlight = useRef(false);
  const attempt = useRef<WorkRequest | null>(null);
  const alive = useRef(true);
  const busyCallback = useRef(onBusy);
  busyCallback.current = onBusy;
  useEffect(() => {
    alive.current = true;
    return () => { alive.current = false; busyCallback.current(false); };
  }, []);
  const current = () => alive.current && authRevision === getApiAuthRevision();
  async function start() {
    if (disabled || inFlight.current || !current() || !canStart()) return;
    // Generate a fresh Work key once. The already-admitted Chat key cannot
    // authorize a different mode; every uncertain Work retry keeps this body.
    attempt.current ??= { sessionId: original.session_id, origin: 'explicit-work', body: {
      input: original.input, request_key: crypto.randomUUID(), mode: 'work',
      ...(original.attachment_refs.length ? { attachment_refs: [...original.attachment_refs] } : {}),
    } };
    const request = attempt.current;
    inFlight.current = true; setBusy(true); setError(''); busyCallback.current(true);
    // The mode is one choice for the whole try-out, also when the person started a new chat in it (`agent:<workspace>:<chat>`).
    const modeSession = original.session_id.startsWith(`agent:${workspaceId}:`) ? `agent:${workspaceId}` : original.session_id;
    const key = ['session-mode', authRevision, workspaceId, modeSession] as const;
    try {
      await cache.cancelQueries({ queryKey: key, exact: true });
      if (!current()) return;
      const selected = await api.selectSessionMode(workspaceId, modeSession, { selected_mode: 'work' });
      if (!current()) return;
      if (selected.session_id !== modeSession || selected.selected_mode !== 'work') {
        throw new Error(t('work.notConfirmedText'));
      }
      cache.setQueryData(key, selected);
      await onSubmit(request);
    } catch (reason) {
      if (current()) setError(reason instanceof Error ? reason.message : t('work.notConfirmedText'));
    } finally {
      inFlight.current = false;
      if (current()) { setBusy(false); busyCallback.current(false); }
    }
  }
  // once, when it may start now; a failure is said below with the button, as before
  const autoTried = useRef(false);
  const automatic = auto && !advanced;
  useEffect(() => {
    if (!automatic || autoTried.current || disabled || !canStart()) return;
    autoTried.current = true;
    void start();
  }, [automatic, disabled]);
  // M2: plain words for what the request needs (never a raw capability name in Simple view); Advanced adds the name.
  const needKey = `work.need.${capability}`;
  const sentence = hasMessage(needKey) ? t(needKey) : t('work.need.other');
  if (automatic && !error) return <div aria-label="Work needed"><p role="status">{t('work.auto')}</p></div>;
  return <div aria-label="Work needed">
    <p>{advanced ? t('work.need.advanced', { text: sentence, name: capability }) : sentence}</p>
    <Button disabled={disabled || busy} onClick={() => void start()}>{t('work.switch')}</Button>
    {busy && <p role="status">{t('work.switching')}</p>}
    {error && <ErrorState title={t('work.notConfirmed')} description={host.phrase(error)} />}
  </div>;
}
