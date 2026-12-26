import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { api, retryTransportOnce } from '../api/client';
import type { SessionModeBody } from '../api/generated';
import { useApiAuthRevision } from '../hooks/useApiAuthRevision';
import { Button, SegmentedControl } from './ui/primitives';
import { useEffect, useRef, useState } from 'react';
import { kernelRunClient } from '../api/kernelRunClient';
import { useText } from '../i18n';
import { useHostText } from './hostPhrases';

type ActiveRun = { runId: string; settled: boolean };

/** Presentation only: a read of the run that is simply on its way (after a send, on page load) draws no line, which would come and
 * go and move what is below it. One that lasts this long is said. */
const UNREAD_NOTICE_AFTER_MS = 2000;

/** Product UX 05.30: selection is host state, separate from an admitted run. */
export function SessionModeControl({ workspaceId, sessionId, activeRun, runUnread = false, runReadFailed = false, onSwitching, disabled = false, compact = false }: {
  workspaceId: string; sessionId: string; activeRun?: ActiveRun; onSwitching?: (value: boolean) => void;
  disabled?: boolean;
  /** The current run's status is not known yet, so it is neither running nor ended: the switch waits. */
  runUnread?: boolean;
  /** The read that would tell it has failed: the wait is said at once. */
  runReadFailed?: boolean;
  /** Simple view draws the same switch, smaller (a view changes what is shown, never what the person may do:  / 05.27). */
  compact?: boolean;
}) {
  const revision = useApiAuthRevision();
  // Discard in-flight display state when its owner/session changes (I11).
  return <ModeSelection key={JSON.stringify([revision, workspaceId, sessionId])}
    workspaceId={workspaceId} sessionId={sessionId} revision={revision} activeRun={activeRun} runUnread={runUnread} runReadFailed={runReadFailed} onSwitching={onSwitching} disabled={disabled} compact={compact} />;
}

function ModeSelection({ workspaceId, sessionId, revision, activeRun, runUnread, runReadFailed, onSwitching, disabled, compact }: {
  workspaceId: string; sessionId: string; revision: number;
  activeRun?: ActiveRun; onSwitching?: (value: boolean) => void;
  disabled: boolean; compact: boolean; runUnread: boolean; runReadFailed: boolean;
}) {
  const cache = useQueryClient();
  const t = useText();
  const host = useHostText();
  const key = ['session-mode', revision, workspaceId, sessionId] as const;
  const selection = useQuery({ queryKey: key, queryFn: () => api.sessionMode(workspaceId, sessionId),
    retry: retryTransportOnce });
  const [target, setTarget] = useState<SessionModeBody['selected_mode'] | null>(null);
  const [stopping, setStopping] = useState(false);
  const [stopError, setStopError] = useState('');
  const requested = useRef(false);
  const switchingRun = useRef('');
  const alive = useRef(true);
  const [unreadLasts, setUnreadLasts] = useState(false);
  useEffect(() => {
    if (!runUnread) return;
    const timer = window.setTimeout(() => setUnreadLasts(true), UNREAD_NOTICE_AFTER_MS);
    return () => { window.clearTimeout(timer); setUnreadLasts(false); };
  }, [runUnread]);
  useEffect(() => {
    alive.current = true;
    return () => { alive.current = false; onSwitching?.(false); };
  }, []);
  const save = useMutation({
    onMutate: async () => { await cache.cancelQueries({ queryKey: key, exact: true }); },
    mutationFn: (selected_mode: SessionModeBody['selected_mode']) =>
      api.selectSessionMode(workspaceId, sessionId, { selected_mode }),
    onSuccess: record => { cache.setQueryData(key, record); if (alive.current) { setTarget(null); setStopping(false); onSwitching?.(false); } },
    onError: () => { if (alive.current && !target) onSwitching?.(false); },
  });
  useEffect(() => {
    // C8: the acknowledgement requests cancellation; the saved terminal run
    // alone permits switching. Unknown operations retain their own fences (I7).
    if (stopping && target && activeRun?.runId === switchingRun.current && activeRun.settled && !requested.current) {
      requested.current = true; save.mutate(target);
    }
  }, [stopping, target, activeRun?.runId, activeRun?.settled]);
  async function stopAndSwitch() {
    if (stopping || !activeRun || !target) return;
    switchingRun.current = activeRun.runId;
    requested.current = false; setStopping(true); setStopError('');
    try { await kernelRunClient.cancel(activeRun.runId); }
    catch { if (alive.current) { setStopping(false); setStopError(t('mode.stopNotConfirmed')); } }
  }
  const error = save.error || selection.error;
  return <div role="group" aria-label="Mode for the next run" className={compact ? 'mode-control mode-control--compact' : 'mode-control'}>
    <p>{t('mode.title')}</p>
    <SegmentedControl value={selection.data?.selected_mode}
      disabled={disabled || runUnread || !selection.data || selection.isError || save.isPending || stopping}
      options={[{ value: 'chat', label: t('mode.chat') }, { value: 'work', label: t('mode.work') }]}
      onChange={mode => {
        if (selection.data?.selected_mode !== mode) {
          if (activeRun && !activeRun.settled) { setTarget(mode); onSwitching?.(true); }
          else { onSwitching?.(true); save.mutate(mode); }
        }
      }} />
    {target && <div>
      <p>{t('mode.stopFirst', { mode: target === 'chat' ? t('mode.chat') : t('mode.work') })}</p>
      <Button disabled={stopping} onClick={() => void stopAndSwitch()}>{stopping ? t('mode.stopping') : t('mode.stopSwitch')}</Button>
      {!stopping && <Button onClick={() => { setTarget(null); setStopError(''); onSwitching?.(false); }}>{t('mode.keep')}</Button>}
    </div>}
    {stopError && <p role="alert">{stopError}</p>}
    {save.isError && requested.current && <Button onClick={() => { if (target) save.mutate(target); }}>{t('mode.retrySwitch')}</Button>}
    {selection.isPending && <p role="status" className="ui-secondary">{t('mode.loading')}</p>}
    {save.isPending && <p role="status" className="ui-secondary">{t('mode.saving')}</p>}
    {runUnread && (runReadFailed || unreadLasts) && selection.data && !selection.isError && <p role="status" className="ui-secondary">{t('mode.runUnread')}</p>}
    {error && <div role="alert" className="ui-error">
      <p>{host.phrase(error.message)}</p>
      {selection.isError && <Button onClick={() => { void selection.refetch(); }}>{t('mode.tryAgain')}</Button>}
    </div>}
  </div>;
}
