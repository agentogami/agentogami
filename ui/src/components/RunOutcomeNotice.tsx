import { useEffect, useRef, useState } from 'react';
import { Link } from 'react-router-dom';
import { useQuery } from '@tanstack/react-query';
import { getApiAuthRevision, requestJson } from '../api/client';
import { paymentNeededEvent, type PaymentNeeded } from '../api/paymentNeeded';
import { kernelRunClient } from '../api/kernelRunClient';
import { useLanguage, useText } from '../i18n';
import { failureCause, failureKind, failureNext, fixedInModels, MODELS_SETTINGS_PATH, type ServerKeyHelp } from './runWords';
import { useAuth } from '../hooks/useAuth';
import { useProvidersView } from '../hooks/useProviders';
import { useOperatorAccess } from '../api/operatorClient';
import { requestOf } from './actionWords';
import { RequestDetails } from './RequestDetails';
import { Button, ErrorState, Loader } from './ui/primitives';
import type { UnknownOperation } from '../api/generated';

/** M4 + M5 (e2e lane B). Under the status line of a turn:
 * - a FAILED turn says why in plain words and what to do (try again in a moment; the button sends the same message again; a
 *   refused account or key, `reason` `provider_auth`, says retrying will not help until the administrator checks it; a missing
 *   own key or model settings this deployment cannot run, `byok_key_unavailable` or `model_settings_refused`, link to Models &
 *   Providers, where they are fixed);
 * - an INTERRUPTED turn (the host restarted mid-run) offers Resume, which asks the host to continue the same run
 *   (`POST /api/runs/{id}/resume`) and then follows it again. Neither shows a spinner or Stop (the callers draw those only
 *   for a run that is working). */
type DayLimit = { used_up: boolean; renews_at: string; lifted_by: 'plan' | 'operator' };

/** A turn stopped on its budget: when the person's day row is what is used up (hosts/day_limit.py), one sentence says when it renews
 * and what lifts it before then (a plan or credits, through the payment dialog's hook; or the operator), and no Try again is offered
 * (it would stop the same way). Otherwise, or while the read is not in, the turn's usual Try again. */
function BudgetStop({ onTryAgain }: { onTryAgain?: () => void }) {
  const t = useText();
  const { language } = useLanguage();
  const read = useQuery({ queryKey: ['day-limit'], retry: false, staleTime: 0,
    queryFn: ({ signal }) => requestJson<DayLimit>('/api/account/day-limit', { signal, cache: 'no-store' }) });
  const day = read.data;
  if (day?.used_up) {
    const time = new Date(day.renews_at).toLocaleTimeString(language === 'en' ? undefined : language, { hour: '2-digit', minute: '2-digit' });
    return <div className="run-notice" data-stop="day-limit">
      <p role="status">{t(day.lifted_by === 'plan' ? 'run.dayLimit.plan' : 'run.dayLimit.operator', { time })}</p>
      {day.lifted_by === 'plan' && <Button variant="primary" onClick={() => window.dispatchEvent(new CustomEvent<PaymentNeeded>(paymentNeededEvent,
        { detail: { code: 'plan_required' } }))}>{t('run.dayLimit.plans')}</Button>}
    </div>;
  }
  if (read.isPending || !onTryAgain) return null;
  return <div className="run-notice"><Button onClick={onTryAgain}>{t('run.tryAgainKept')}</Button></div>;
}

/** A refused account or key on a self-hosted server, read by its owner: where the server's key goes (the `.env` variables its chat
 * models need, and Studio's Models and keys page when the person is the operator). Null for anyone else, on Cloud, and on a host that
 * names no variable, who keep the administrator line. Asked only when a turn failed on a refused key. */
function useServerKeyHelp(asked: boolean): ServerKeyHelp | null {
  const auth = useAuth();
  const owner = auth.role === 'owner';
  const view = useProvidersView(asked && owner).data;
  const operator = useOperatorAccess();
  if (!asked || !owner || view?.deployment_mode !== 'self_hosted') return null;
  const keys = view.server_keys ?? [];
  const unset = keys.filter(key => !key.set);
  return { variables: (unset.length > 0 ? unset : keys).map(key => key.variable), operator: Boolean(operator.data) };
}

export function RunOutcomeNotice({ runId, status, failure, reason = null, limit = null, onTryAgain, onResumed }: {
  runId: string; status: string; failure: string | null; reason?: string | null; limit?: string | null; onTryAgain?: () => void; onResumed: () => void;
}) {
  const t = useText();
  const server = useServerKeyHelp(status === 'failed' && failureKind(failure, reason) === 'account');
  const [resuming, setResuming] = useState(false);
  const [error, setError] = useState(false);
  const inFlight = useRef(false);
  const alive = useRef(true);
  useEffect(() => { alive.current = true; return () => { alive.current = false; }; }, []);
  async function resume() {
    if (inFlight.current) return;
    const revision = getApiAuthRevision();
    inFlight.current = true; setResuming(true); setError(false);
    try { await kernelRunClient.resume(runId); if (alive.current && revision === getApiAuthRevision()) onResumed(); }
    catch { if (alive.current && revision === getApiAuthRevision()) setError(true); }
    finally { inFlight.current = false; if (alive.current) setResuming(false); }
  }
  if (status === 'failed') return <div className="run-notice">
    <p>{failureCause(t, failure, reason)}</p><p>{failureNext(t, failure, reason, server)}</p>
    {fixedInModels(reason) && <Link className="ui-button ui-button--primary" to={MODELS_SETTINGS_PATH}>{t('run.failed.openModels')}</Link>}
    {server?.operator && server.variables.length > 0 && <Link className="ui-button ui-button--primary" to="/admin/models">{t('run.failed.openServerKeys')}</Link>}
    {onTryAgain && <Button onClick={onTryAgain}>{t('run.tryAgainKept')}</Button>}
  </div>;
  // W7 (slice 2): a turn stopped by a limit (a turn that ran out of time, say) offers the same way on as a failed one: the person's last
  // message again, as a new turn. The status line above it already says which limit.
  if (status === 'limit_reached' && limit === 'budget') return <BudgetStop onTryAgain={onTryAgain} />;
  if (status === 'limit_reached' && onTryAgain) return <div className="run-notice">
    <Button onClick={onTryAgain}>{t('run.tryAgainKept')}</Button></div>;
  if (status === 'needs_reconciliation') return <UnknownOutcome runId={runId} onResumed={onResumed} />;
  if (status === 'interrupted') return <div className="run-notice">
    <p>{t('run.interrupted.help')}</p>
    <Button variant="primary" disabled={resuming} onClick={() => void resume()}>{resuming ? t('run.resuming') : t('run.resume')}</Button>
    {error && <ErrorState title={t('run.resumeFailed')} />}
  </div>;
  return null;
}

/** a turn that stopped because an action's outcome is unknown. Each such action says what was tried and where to look,
 * and the person says whether it happened. The answer is bound to the digest of the action shown, records what happened and
 * sends nothing again; once every one is answered, the same run continues (`resume`) and the brain reads the answer. */
function UnknownOutcome({ runId, onResumed }: { runId: string; onResumed: () => void }) {
  const t = useText();
  const [items, setItems] = useState<UnknownOperation[] | null>(null);
  const [failed, setFailed] = useState<'load' | 'save' | null>(null);
  const [busy, setBusy] = useState('');
  const alive = useRef(true);
  useEffect(() => {
    alive.current = true;
    const abort = new AbortController();
    kernelRunClient.unknown(runId, abort.signal).then(found => { if (alive.current) setItems(found); })
      .catch(() => { if (alive.current && !abort.signal.aborted) setFailed('load'); });
    return () => { alive.current = false; abort.abort(); };
  }, [runId]);
  async function answer(item: UnknownOperation, resolution: 'applied' | 'not_applied') {
    if (busy) return;
    const revision = getApiAuthRevision();
    setBusy(item.op_id); setFailed(null);
    try {
      await kernelRunClient.resolve(item.op_id, { resolution, digest: item.digest });
      const left = (items ?? []).filter(other => other.op_id !== item.op_id);
      if (!alive.current || revision !== getApiAuthRevision()) return;
      setItems(left);
      if (left.length === 0) { await kernelRunClient.resume(runId); if (alive.current) onResumed(); }
    } catch { if (alive.current) setFailed('save'); }
    finally { if (alive.current) setBusy(''); }
  }
  if (failed === 'load') return <div className="run-notice"><ErrorState title={t('run.unknown.loadFailed')} /></div>;
  if (items === null) return <div className="run-notice"><Loader label={t('run.unknown.loading')} /></div>;
  return <div className="run-notice" aria-label={t('run.unknown.title')} role="group">
    <p>{t('run.unknown.help')}</p>
    {items.map(item => <div key={item.op_id} className="run-notice">
      <p>{t('run.unknown.what')} <bdi>{requestOf(item.description).said || t('run.unknown.anAction')}</bdi></p>
      <RequestDetails description={item.description} />
      <p>{item.destination ? <>{t('run.unknown.check')} <bdi>{item.destination}</bdi>.</> : t('run.unknown.checkSystem')}</p>
      <div className="ui-actions">
        <Button disabled={Boolean(busy)} onClick={() => void answer(item, 'applied')}>{t('run.unknown.happened')}</Button>
        <Button disabled={Boolean(busy)} onClick={() => void answer(item, 'not_applied')}>{t('run.unknown.notHappened')}</Button>
      </div>
    </div>)}
    {items.length === 0 && <p>{t('run.unknown.none')}</p>}
    {failed === 'save' && <ErrorState title={t('run.unknown.saveFailed')} />}
  </div>;
}
