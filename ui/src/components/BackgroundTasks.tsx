import { useEffect, useRef, useState } from 'react';
import { useQuery } from '@tanstack/react-query';
import { Pause, Play, Square } from 'lucide-react';
import { api, ApiFixError, retryTransportOnce } from '../api/client';
import type { BackgroundTask } from '../api/generated';
import { useText } from '../i18n';
import { Badge, Button, Dialog } from './ui/primitives';
import './BackgroundTasks.css';

/** NET-NEW: how often the list is read again while there is something to follow (a hidden tab does not poll). A task starts or ends on
 * its own, so the list cannot rest on what the person last clicked; ten seconds is a quiet read for one small answer. */
const POLL_MS = 10_000;

type Say = ReturnType<typeof useText>;

/**  (the / follow-up): the person's own background tasks that hold a place toward their cap, or are paused. Each can
 * be paused, or resumed when paused, and stopped, when this token may change tasks (`can_control`). Stop asks first and says it cannot
 * be undone: `stopped` is final in the task state machine. A stopped or finished task is listed only while something it started
 * still holds its place, and has no buttons. Nothing is drawn when there is no such task. The host decides every change (ownership,
 * revision, allowance, policy); a refusal comes with a code that is shown in Studio's own language, and the list is read again after
 * every change, whether it worked or not.
 *
 * Resume is offered only when the host says it can work (`can_resume`: the task's allowance is not used up, the rule Resume itself
 * applies). A paused task whose time or allowance ran out can only be stopped, and when two or more are, one "Stop all that ran
 * out" asks once and stops them one after the other, each with the revision this list showed; a refusal is said in the usual words. */
export function BackgroundTasks({ authRevision, simpleTalk = false, built = true, going = '' }: {
  authRevision: number; simpleTalk?: boolean; built?: boolean;
  /** what runs on the page now (a turn, a self-test), '' when nothing does: a task begins and ends with these */
  going?: string;
}) {
  const t = useText();
  // Asked again on the interval while a task is listed, or while something runs that may start one for a token that may change tasks (and
  // until a first answer is in). An empty list with nothing running, or one this token may not change, is left alone.
  const list = useQuery({ queryKey: ['background-tasks', authRevision], queryFn: ({ signal }) => api.backgroundTasks(signal),
    refetchInterval: ({ state: { data } }) => !data || (data.tasks?.length ?? 0) > 0 || (data.can_control && going !== '') ? POLL_MS : false,
    retry: retryTransportOnce });
  const refetch = list.refetch, was = useRef(going);
  useEffect(() => { if (was.current !== going) { was.current = going; void refetch(); } }, [going, refetch]);
  const [pending, setPending] = useState(false);
  const [error, setError] = useState('');
  const [confirming, setConfirming] = useState<BackgroundTask | null>(null);
  const [confirmingAll, setConfirmingAll] = useState<BackgroundTask[] | null>(null);
  const inFlight = useRef(false);
  const rawTasks = list.data?.tasks ?? [];
  // In Simple view on an agent's Talk page, hide unactionable ended/holding concurrency slots (Advanced-only diagnostic)
  // and hide account-wide build/self-test tasks from other agents when this agent has not been built yet.
  const tasks = simpleTalk
    ? rawTasks.filter(task =>
      task.state !== 'stopped' && task.state !== 'done' && task.state !== 'partial'
      && (built || (task.kind !== 'self_test' && task.kind !== 'improvement')))
    : rawTasks;
  const canControl = list.data?.can_control === true;
  const ranOut = tasks.filter(ranOutOf);
  async function change(task: BackgroundTask, state: 'paused' | 'stopped' | 'active') {
    if (inFlight.current) return;
    inFlight.current = true; setPending(true); setError('');
    try { await api.controlTask(task.task_id, { state, expected_revision: task.revision }); }
    catch (reason) { setError(refusal(reason, t)); }
    finally { inFlight.current = false; setPending(false); setConfirming(null); void list.refetch(); }
  }
  async function stopAll(chosen: BackgroundTask[]) {
    if (inFlight.current) return;
    inFlight.current = true; setPending(true); setError('');
    const failed: unknown[] = [];
    try {
      for (const task of chosen) {   // one after the other, each with the revision the list showed for it
        try { await api.controlTask(task.task_id, { state: 'stopped', expected_revision: task.revision }); }
        catch (reason) { failed.push(reason); }
      }
      if (failed.length > 0) setError(`${t('tasks.stopAllPartial', { failed: failed.length, total: chosen.length })} ${refusal(failed[0], t)}`);
    } finally { inFlight.current = false; setPending(false); setConfirmingAll(null); void list.refetch(); }
  }
  if (tasks.length === 0) return null;
  return <section aria-label={t('tasks.title')} className="bg-tasks">
    <div className="bg-tasks__head">
      <h3>{t('tasks.title')}</h3>
      {canControl && ranOut.length >= 2 && <Button variant="danger" disabled={pending} onClick={() => setConfirmingAll(ranOut)}>
        <Square aria-hidden="true" strokeWidth={1.75} />{t('tasks.stopAll')}</Button>}
    </div>
    <ul className="bg-tasks__list">
      {tasks.map(task => {
        const paused = task.state === 'paused';
        const ended = task.state === 'stopped' || task.state === 'done' || task.state === 'partial';
        const why = reasonWords(task, t, canControl);
        return <li key={task.task_id} className="bg-tasks__row">
          <div className="bg-tasks__what">
            <div dir="auto" title={titleOf(task, t)} className="bg-tasks__objective">{titleOf(task, t)}</div>
            {why && <div className="bg-tasks__why">{why}</div>}
          </div>
          <Badge tone={paused ? 'warning' : task.state === 'active' || task.state === 'verifying' ? 'success' : 'neutral'}>{stateWords(task, t)}</Badge>
          {canControl && !ended && <span className="bg-tasks__actions">
            {paused
              ? task.can_resume !== false && <Button variant="quiet" disabled={pending} aria-label={t('tasks.resumeLabel', { name: titleOf(task, t) })}
                  onClick={() => void change(task, 'active')}><Play aria-hidden="true" strokeWidth={1.75} />{t('tasks.resume')}</Button>
              : <Button variant="quiet" disabled={pending} aria-label={t('tasks.pauseLabel', { name: titleOf(task, t) })}
                  onClick={() => void change(task, 'paused')}><Pause aria-hidden="true" strokeWidth={1.75} />{t('tasks.pause')}</Button>}
            <Button variant="danger" disabled={pending} aria-label={t('tasks.stopLabel', { name: titleOf(task, t) })}
              onClick={() => setConfirming(task)}><Square aria-hidden="true" strokeWidth={1.75} />{t('tasks.stop')}</Button>
          </span>}
        </li>;
      })}
    </ul>
    {error && <p role="alert" className="bg-tasks__error">{error}</p>}
    {!error && list.isError && <p role="status" className="bg-tasks__note">{t('tasks.stale')}</p>}
    <Dialog open={confirming !== null} title={t('tasks.stopTitle')} onClose={() => { if (!inFlight.current) setConfirming(null); }}>
      {confirming && <>
        <p>{t('tasks.stopText')}</p>
        <div dir="auto" className="bg-tasks__quote">{titleOf(confirming, t)}</div>
        <div className="ui-actions">
          <Button data-dialog-autofocus disabled={pending} onClick={() => setConfirming(null)}>{t('ui.cancel')}</Button>
          <Button variant="danger" disabled={pending} aria-busy={pending || undefined} onClick={() => void change(confirming, 'stopped')}>{t('tasks.stopConfirm')}</Button>
        </div>
      </>}
    </Dialog>
    <Dialog open={confirmingAll !== null} title={t('tasks.stopAllTitle', { count: confirmingAll?.length ?? 0 })} onClose={() => { if (!inFlight.current) setConfirmingAll(null); }}>
      {confirmingAll && <>
        <p>{t('tasks.stopText')}</p>
        <ul className="bg-tasks__quotes">{confirmingAll.map(task => <li key={task.task_id} dir="auto" className="bg-tasks__quote">{titleOf(task, t)}</li>)}</ul>
        <div className="ui-actions">
          <Button data-dialog-autofocus disabled={pending} onClick={() => setConfirmingAll(null)}>{t('ui.cancel')}</Button>
          <Button variant="danger" disabled={pending} aria-busy={pending || undefined}
            onClick={() => void stopAll(confirmingAll)}>{t('tasks.stopAllConfirm', { count: confirmingAll.length })}</Button>
        </div>
      </>}
    </Dialog>
  </section>;
}

/** a build's host-made task (the host names its `kind`) is titled in the person's language; any other shows its own objective. */
function titleOf(task: BackgroundTask, t: Say) {
  return task.kind === 'improvement' ? t('tasks.kind.improvement') : task.kind === 'self_test' ? t('tasks.kind.self_test') : task.objective;
}

const REFUSED = {
  stale: 'tasks.refused.stale', final: 'tasks.refused.final', not_allowed: 'tasks.refused.notAllowed', allowance_ended: 'tasks.refused.allowanceEnded',
  person_cap_full: 'tasks.refused.personCapFull', assistant_busy: 'tasks.refused.assistantBusy', policy_approval: 'tasks.refused.policyApproval',
  policy_paused: 'tasks.refused.policyPaused', still_stopping: 'tasks.refused.stillStopping', no_authority: 'tasks.refused.noAuthority',
  refused: 'tasks.refused.refused', unknown_step: 'tasks.refused.unknownStep', usage_unavailable: 'tasks.refused.usageUnavailable',
  start_unconfirmed: 'tasks.refused.startUnconfirmed',
} as const;

/** A refusal in Studio's own words, by the host's code (the language the person chose, never the host's English). An answer with no
 * code the page knows, from an older host, shows the host's sentence; a missing task, or any failure that gave no sentence (the
 * network, a 5xx), is said in Studio's words. */
function refusal(reason: unknown, t: Say): string {
  if (reason instanceof ApiFixError) {
    if (reason.status === 404) return t('tasks.gone');
    if (reason.reason !== undefined && reason.reason in REFUSED) return t(REFUSED[reason.reason as keyof typeof REFUSED]);
    if ((reason.status === 403 || reason.status === 409) && !/^HTTP \d+/.test(reason.message)) return reason.message;
  }
  return t('tasks.changeFailed');
}

/** A paused task the host says cannot be resumed: its time or allowance ran out, so the only thing left to do with it is stop it. */
function ranOutOf(task: BackgroundTask): boolean {
  return task.state === 'paused' && task.can_resume === false;
}

function stateWords(task: BackgroundTask, t: Say): string {
  if (task.state === 'paused') return t('tasks.paused');
  if (task.state === 'stopped') return t('tasks.stopped');
  if (task.state === 'done' || task.state === 'partial') return t('tasks.finished');
  return task.state === 'active' || task.state === 'verifying' ? t('tasks.running') : t('tasks.waiting');
}

/** Why a task waits or is paused, when the host says so; a pause the person made needs no explanation. */
function reasonWords(task: BackgroundTask, t: Say, canControl: boolean): string {
  if (task.state === 'stopped' || task.state === 'done' || task.state === 'partial') return t('tasks.why.holding');
  if (task.state === 'open') return t('tasks.why.start');
  // A pause's Resume starts a new run of the task, and that run counts against the task's allowance. When the host says
  // the allowance is used up (`can_resume` false; a host without the field keeps Resume) there is no Resume to explain, only the reason.
  if (task.state === 'paused') return ranOutOf(task) || task.waiting_reason === 'limits' ? t('tasks.why.limits') : canControl ? t('tasks.resumeNote') : '';
  switch (task.waiting_reason) {
    case 'approval': return t('tasks.why.approval');
    case 'input': return t('tasks.why.input');
    case 'child': return t('tasks.why.child');
    case 'schedule': return t('tasks.why.schedule');
    default: return '';
  }
}
