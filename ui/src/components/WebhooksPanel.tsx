import { Check, Copy, Plus, Webhook as WebhookIcon } from 'lucide-react';
import { useEffect, useRef, useState, type FormEvent } from 'react';
import { useQuery, useQueryClient } from '@tanstack/react-query';
import { Link } from 'react-router-dom';
import { ApiFixError } from '../api/client';
import { createWebhook, deleteWebhook, listWebhooks, rotateWebhookSecret, setWebhookEnabled, type Webhook, type WebhookDelivery,
  type WebhookLimits } from '../api/webhooksClient';
import { useFormat } from '../console/parts';
import { useApiAuthRevision } from '../hooks/useApiAuthRevision';
import { useText, type MessageKey } from '../i18n';
import { Badge, Button, Field, Loader } from './ui/primitives';
import './ConnectPanel.css';
import './WebhooksPanel.css';
import '../chat/bidi.css';

/** The host's bounds on a trigger's words (hosts/golive_spool.py `HOOK_NAME_CHARS`, `HOOK_INSTRUCTION_CHARS`). */
export const WEBHOOK_NAME_MAX = 60;
export const WEBHOOK_INSTRUCTION_MAX = 2000;
const REASONS = ['signature', 'timestamp', 'off', 'rate', 'invalid_json', 'not_live', 'delivery_id'];

function errorKey(error: unknown, fallback: MessageKey): MessageKey {
  if (!(error instanceof ApiFixError)) return fallback;
  if (error.status === 409 && error.code === 'trigger_limit') return 'webhooks.error.limit';
  if (error.status === 422) return 'webhooks.error.input';
  if (error.status === 403 || error.status === 404) return 'webhooks.error.owner';
  return fallback;
}

/** Fields typed as "a, b c": top-level names, each kept once. */
export function parseFields(raw: string): string[] {
  return [...new Set(raw.split(/[,\s]+/).map(item => item.trim()).filter(Boolean))];
}

function CopyLine({ label, value, copyLabel }: { label: string; value: string; copyLabel: string }) {
  const t = useText();
  const [done, setDone] = useState(false);
  const timer = useRef(0);
  useEffect(() => () => window.clearTimeout(timer.current), []);
  return <div className="connect-fact">
    <span className="connect-fact-label">{label}</span>
    <div className="connect-copy">
      <pre className="connect-value" dir="ltr"><code>{value}</code></pre>
      <Button aria-label={copyLabel} onClick={() => {
        void navigator.clipboard?.writeText(value).then(() => {
          setDone(true); window.clearTimeout(timer.current); timer.current = window.setTimeout(() => setDone(false), 1500);
        }, () => undefined);
      }}>{done ? <Check aria-hidden="true" strokeWidth={1.75} /> : <Copy aria-hidden="true" strokeWidth={1.75} />}{done ? t('webhooks.copied') : t('webhooks.copy')}</Button>
    </div>
  </div>;
}

const addressOf = (hook: Webhook) => hook.url ?? `${window.location.origin}${hook.path}`;

function Secret({ made, limits, onDone }: { made: { hook: Webhook; secret: string; rotated: boolean }; limits: WebhookLimits; onDone: () => void }) {
  const t = useText();
  const f = useFormat();
  return <div className="connect-made" role="status" aria-label={t('webhooks.made.secret')}>
    <p className="connect-made-title" dir="auto">{t(made.rotated ? 'webhooks.made.rotated' : 'webhooks.made.title', { name: made.hook.name })}</p>
    <CopyLine label={t('webhooks.made.url')} value={addressOf(made.hook)} copyLabel={t('webhooks.copyUrl')} />
    <CopyLine label={t('webhooks.made.secret')} value={made.secret} copyLabel={t('webhooks.copySecret')} />
    <p className="connect-note">{t('webhooks.made.how', { window: f.number(limits.window_s), bytes: f.number(limits.body_bytes) })}</p>
    <div className="connect-actions"><Button onClick={onDone}>{t('webhooks.made.done')}</Button></div>
  </div>;
}

function Delivery({ item, workspaceId }: { item: WebhookDelivery; workspaceId: string }) {
  const t = useText();
  const f = useFormat();
  const tone = item.outcome === 'accepted' ? 'success' : item.outcome === 'failed' ? 'warning' : 'danger';
  const reason = item.reason === null ? null : REASONS.includes(item.reason) ? t(`webhooks.reason.${item.reason}` as MessageKey) : t('webhooks.reason.other');
  return <li className="webhook-delivery" data-outcome={item.outcome}>
    <span className="webhook-delivery-when">{f.when(item.at)}</span>
    <Badge tone={tone}>{t(`webhooks.outcome.${item.outcome}` as MessageKey)}</Badge>
    {reason && <span className="webhook-delivery-why" dir="auto">{reason}</span>}
    {item.run_id && <span className="webhook-delivery-run" dir="ltr">{t('webhooks.run', { id: item.run_id })}</span>}
    {item.run_id && item.outcome === 'accepted' && <Link className="webhook-delivery-open"
      to={`/workspaces/${encodeURIComponent(workspaceId)}/agent/conversations?open_run=${encodeURIComponent(item.run_id)}`}>{t('webhooks.openRun')}</Link>}
  </li>;
}

function Row({ hook, workspaceId, onChanged, onSecret }: { hook: Webhook; workspaceId: string; onChanged: () => void;
  onSecret: (hook: Webhook, secret: string) => void }) {
  const t = useText();
  const [confirming, setConfirming] = useState<'rotate' | 'delete' | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  async function act(work: () => Promise<void>) {
    setBusy(true); setError('');
    try { await work(); setConfirming(null); onChanged(); }
    catch (reason) { setError(t(errorKey(reason, 'webhooks.error.save'))); }
    finally { setBusy(false); }
  }
  return <li className="connect-key webhook" data-enabled={hook.enabled} aria-label={hook.name}>
    <div className="connect-key-head">
      <span className="connect-key-name" dir="auto">{hook.name}</span>
      <Badge tone={hook.enabled ? 'success' : 'neutral'}>{hook.enabled ? t('webhooks.on') : t('webhooks.offBadge')}</Badge>
    </div>
    <CopyLine label={t('webhooks.made.url')} value={addressOf(hook)} copyLabel={t('webhooks.copyUrl')} />
    <dl className="connect-key-facts webhook-facts">
      <div><dt>{t('webhooks.instruction')}</dt><dd dir="auto">{hook.instruction}</dd></div>
      <div><dt>{t('webhooks.fields')}</dt><dd dir="ltr">{hook.fields.length ? hook.fields.join(', ') : t('webhooks.allFields')}</dd></div>
    </dl>
    <div className="connect-actions">
      <Button disabled={busy} onClick={() => void act(async () => { await setWebhookEnabled(workspaceId, hook.trigger_id, !hook.enabled); })}>
        {hook.enabled ? t('webhooks.turnOff') : t('webhooks.turnOn')}</Button>
      <Button variant="quiet" disabled={busy} onClick={() => setConfirming('rotate')}>{t('webhooks.rotate')}</Button>
      <Button variant="quiet" disabled={busy} onClick={() => setConfirming('delete')}>{t('webhooks.delete')}</Button>
    </div>
    {confirming && <div className="connect-confirm" role="group" aria-label={confirming === 'rotate' ? t('webhooks.rotate') : t('webhooks.delete')}>
      <p dir="auto">{t(confirming === 'rotate' ? 'webhooks.rotateConfirm' : 'webhooks.deleteConfirm', { name: hook.name })}</p>
      <div className="connect-actions">
        <Button disabled={busy} autoFocus onClick={() => setConfirming(null)}>{t('webhooks.no')}</Button>
        <Button variant="danger" disabled={busy} aria-busy={busy || undefined} onClick={() => void act(async () => {
          if (confirming === 'rotate') { const made = await rotateWebhookSecret(workspaceId, hook.trigger_id); onSecret(made.trigger, made.secret); }
          else await deleteWebhook(workspaceId, hook.trigger_id);
        })}>{confirming === 'rotate' ? t('webhooks.rotateYes') : t('webhooks.deleteYes')}</Button>
      </div>
    </div>}
    {error && <p role="alert" className="connect-error" dir="auto">{error}</p>}
    <div className="webhook-deliveries" role="group" aria-label={t('webhooks.deliveries')}>
      <span className="connect-fact-label">{t('webhooks.deliveries')}</span>
      {hook.deliveries.length === 0 ? <p className="connect-note">{t('webhooks.deliveries.none')}</p>
        : <ul>{hook.deliveries.map(item => <Delivery key={item.id} item={item} workspaceId={workspaceId} />)}</ul>}
    </div>
  </li>;
}

/** where the client's staff let another system start this agent. It shows the host's answer: the state (only a live internal agent
 * takes a call), the triggers with their last calls, and a form to add one. A trigger's signing secret is shown once, held only in this
 * component's state (no cache, no storage): a reload or "I have saved it" ends it. */
export function WebhooksPanel({ workspaceId }: { workspaceId: string }) {
  const t = useText();
  const f = useFormat();
  const revision = useApiAuthRevision();
  const cache = useQueryClient();
  const queryKey = ['webhooks', revision, workspaceId];
  const view = useQuery({ queryKey, retry: false, queryFn: ({ signal }) => listWebhooks(workspaceId, signal) });
  const [name, setName] = useState('');
  const [instruction, setInstruction] = useState('');
  const [fields, setFields] = useState('');
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const [made, setMade] = useState<{ hook: Webhook; secret: string; rotated: boolean } | null>(null);
  const label = t('webhooks.title');
  const refresh = () => { void cache.invalidateQueries({ queryKey: ['webhooks'] }); };

  if (view.isPending) return <section className="connect webhooks" aria-label={label} aria-busy="true">
    <h3><WebhookIcon aria-hidden="true" strokeWidth={1.75} />{label}</h3><Loader label={t('webhooks.loading')} /></section>;
  if (!view.data) return <section className="connect webhooks" aria-label={label}>
    <h3><WebhookIcon aria-hidden="true" strokeWidth={1.75} />{label}</h3>
    <div role="alert"><p className="connect-error">{t('webhooks.error.load')}</p><Button onClick={() => void view.refetch()}>{t('webhooks.retry')}</Button></div></section>;
  const { state, triggers, limits } = view.data;
  const open = state === 'ready' || state === 'not_live';

  async function create(event: FormEvent) {
    event.preventDefault();
    if (!name.trim() || !instruction.trim() || busy) return;
    setBusy(true); setError('');
    try {
      const created = await createWebhook(workspaceId, { name: name.trim(), instruction: instruction.trim(), fields: parseFields(fields) });
      setMade({ hook: created.trigger, secret: created.secret, rotated: false }); setName(''); setInstruction(''); setFields('');
    } catch (reason) { setError(t(errorKey(reason, 'webhooks.error.save'), { max: f.number(limits.triggers) })); }
    finally { setBusy(false); refresh(); }
  }

  return <section className="connect webhooks" aria-label={label} data-state={state}>
    <h3><WebhookIcon aria-hidden="true" strokeWidth={1.75} />{label}</h3>
    <p className="connect-intro">{t('webhooks.intro')}</p>
    {state !== 'ready' && <p className="connect-state" role="status">{t(`webhooks.state.${state}` as MessageKey)}</p>}
    {made && <Secret made={made} limits={limits} onDone={() => setMade(null)} />}
    {open && <form className="connect-block webhook-form" aria-label={t('webhooks.new.title')} onSubmit={event => void create(event)}>
      <h4>{t('webhooks.new.title')}</h4>
      <Field label={t('webhooks.new.name')} hint={t('webhooks.new.nameHint')}>{(id, hint) =>
        <input id={id} aria-describedby={hint} value={name} maxLength={WEBHOOK_NAME_MAX} autoComplete="off" dir="auto" onChange={event => setName(event.target.value)} />}</Field>
      <Field label={t('webhooks.new.instruction')} hint={t('webhooks.new.instructionHint')}>{(id, hint) =>
        <textarea id={id} aria-describedby={hint} value={instruction} maxLength={WEBHOOK_INSTRUCTION_MAX} rows={3} dir="auto" onChange={event => setInstruction(event.target.value)} />}</Field>
      <Field label={t('webhooks.new.fields')} hint={t('webhooks.new.fieldsHint')}>{(id, hint) =>
        <input id={id} aria-describedby={hint} value={fields} autoComplete="off" dir="ltr" spellCheck={false} onChange={event => setFields(event.target.value)} />}</Field>
      <div className="connect-actions">
        <Button type="submit" variant="primary" disabled={!name.trim() || !instruction.trim() || busy} aria-busy={busy || undefined}>
          <Plus aria-hidden="true" strokeWidth={1.75} />{busy ? t('webhooks.new.creating') : t('webhooks.new.create')}</Button>
      </div>
      {error && <p role="alert" className="connect-error" dir="auto">{error}</p>}
      <p className="connect-note">{t('webhooks.limits', { max: f.number(limits.triggers), perMinute: f.number(limits.per_minute) })}</p>
    </form>}
    {(open || triggers.length > 0) && <div className="connect-block" role="group" aria-label={t('webhooks.list')}>
      <h4>{t('webhooks.list')}</h4>
      {triggers.length === 0 ? <p className="connect-note">{t('webhooks.none')}</p>
        : <ul className="connect-keys">{triggers.map(hook => <Row key={hook.trigger_id} hook={hook} workspaceId={workspaceId} onChanged={refresh}
          onSecret={(changed, secret) => setMade({ hook: changed, secret, rotated: true })} />)}</ul>}
    </div>}
  </section>;
}
