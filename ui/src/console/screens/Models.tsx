import { useEffect, useState, type FormEvent } from 'react';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { CircleAlert, CircleCheck, CircleX, KeyRound, LoaderCircle, Plus, RefreshCw } from 'lucide-react';
import { useText, type MessageKey } from '../../i18n';
import { Badge, Button, ErrorState, Field, Toast } from '../../components/ui/primitives';
import { ApiError, models, type ModelState, type ProbeStep, type ProviderChoice } from '../api';
import { Nothing, PageHeader, Panel, Skeleton, useFormat } from '../parts';
import { roleLabel } from './Overview';

const problemKey = (error: unknown): MessageKey => {
  if (error instanceof ApiError && error.status === 409) return 'owner.models.busy';
  if (error instanceof ApiError && error.status === 422) return 'owner.models.refused';
  return 'owner.models.failed';
};

/** the live step's one plain line: how long the first word and the whole answer took, whether the words streamed,
 * and the role's thinking level with what became of it. */
function Timing({ step }: { step: ProbeStep }) {
  const t = useText();
  const f = useFormat();
  const parts: string[] = [];
  if (step.total_ms !== undefined) {
    parts.push(step.first_word_ms !== undefined
      ? t('owner.probe.timing', { first: f.seconds(step.first_word_ms), total: f.seconds(step.total_ms) })
      : t('owner.probe.timingTotal', { total: f.seconds(step.total_ms) }));
    if (step.delivery) parts.push(t(`owner.probe.delivery.${step.delivery}` as MessageKey));
  }
  if (step.thinking) {
    const level = t(`owner.probe.level.${step.thinking}` as MessageKey);
    parts.push(step.thinking_outcome
      ? t('owner.probe.thinking', { level, outcome: t(`owner.probe.thinking.${step.thinking_outcome}` as MessageKey) })
      : t('owner.probe.thinkingSent', { level }));
  } else if (step.total_ms !== undefined) parts.push(t('owner.probe.thinkingDefault'));
  return parts.length ? <span className="oc-probe-detail">{parts.join(' ')}</span> : null;
}

function Steps({ steps }: { steps: ProbeStep[] }) {
  const t = useText();
  const f = useFormat();
  return <ol className="oc-probe">{steps.map(step => <li key={step.step} className={step.ok ? 'is-ok' : 'is-bad'}>
    {step.ok ? <CircleCheck aria-hidden="true" strokeWidth={1.75} /> : <CircleX aria-hidden="true" strokeWidth={1.75} />}
    <span><span className="oc-probe-title">{t(`owner.probe.step.${step.step}` as MessageKey)}</span>
      <span className="oc-probe-detail">{step.step === 'context'
        ? t(`owner.probe.context.${step.outcome}` as MessageKey, { have: f.number(step.context_tokens ?? 0), need: f.number(step.required_tokens ?? 0),
          needRaw: String(step.required_tokens ?? '') })
        : t(`owner.probe.${step.outcome}` as MessageKey)}{step.status !== null && ` (${step.status})`}</span>
      {step.step === 'live' && <Timing step={step} />}</span>
  </li>)}</ol>;
}

function ProviderCard({ choice, state }: { choice: ProviderChoice; state: ModelState }) {
  const t = useText();
  const queries = useQueryClient();
  const [editing, setEditing] = useState(false);
  const [key, setKey] = useState('');
  const [address, setAddress] = useState(choice.key_address ?? choice.base_url ?? '');
  const [model, setModel] = useState('');
  const [live, setLive] = useState(false);
  const askable = state.changeable_roles.filter(name => name !== 'embedding');   // an embedding model takes no thinking level
  const [askAs, setAskAs] = useState(askable.includes('main') ? 'main' : askable[0] ?? '');
  const [steps, setSteps] = useState<ProbeStep[] | null>(null);
  const [message, setMessage] = useState('');
  const inUse = state.providers.some(provider => provider.screen && provider.name === `owner-${choice.id}`);
  const save = useMutation({
    mutationFn: () => models.setKey(choice.id, key.trim(), choice.fixed_address ? undefined : address.trim()),
    onSuccess: () => { setKey(''); setEditing(false); setMessage(t('owner.models.keySaved')); void queries.invalidateQueries({ queryKey: ['models'] }); },
    onError: error => setMessage(t(problemKey(error))),
  });
  const remove = useMutation({
    mutationFn: () => models.removeKey(choice.id),
    onSuccess: () => { setMessage(t('owner.models.keyRemoved')); void queries.invalidateQueries({ queryKey: ['models'] }); },
    onError: error => setMessage(t(error instanceof ApiError && error.status === 409 ? 'owner.models.inUse' : problemKey(error))),
  });
  const test = useMutation({
    mutationFn: () => models.test({ provider: choice.id, key: key.trim() || undefined, base_url: choice.fixed_address ? undefined : address.trim() || undefined,
      model: model.trim() || undefined, live, ...(live && askAs ? { role: askAs } : {}) }),
    onSuccess: result => { setSteps(result.steps); setMessage(''); },
    onError: error => { setSteps(null); setMessage(t(problemKey(error))); },
  });
  const addressField = <Field label={t('owner.models.address')} hint={t('owner.models.addressHint')}>{(id, hint) =>
    <input id={id} aria-describedby={hint} className="oc-input oc-input--mono" value={address} onChange={event => setAddress(event.target.value)}
      placeholder="https://" spellCheck={false} />}</Field>;
  const missingKey = choice.needs_key && !choice.key_set && !key.trim();
  return <li className="oc-provider">
    <div className="oc-provider-head">
      <span className="oc-provider-icon" aria-hidden="true"><KeyRound strokeWidth={1.75} /></span>
      <div className="oc-provider-name"><span>{choice.label}</span>
        <span className="oc-note">{choice.key_set ? t('owner.models.keyAt', { hint: choice.key_hint ?? '', address: choice.key_address ?? '' })
          : choice.needs_key ? t('owner.models.noKey') : t('owner.models.noKeyNeeded')}</span></div>
      {choice.key_set ? <Badge tone="success" mark>{t('owner.models.keySet')}</Badge> : choice.needs_key ? <Badge>{t('owner.models.keyNotSet')}</Badge> : null}
      {inUse && <Badge tone="brand">{t('owner.models.serving')}</Badge>}
    </div>
    {editing ? <form className="oc-provider-form" onSubmit={(event: FormEvent) => { event.preventDefault(); if (key.trim()) save.mutate(); }}>
      {!choice.fixed_address && addressField}
      <Field label={t('owner.models.key')} hint={t('owner.models.keyHint')}>{(id, hint) =>
        <input id={id} aria-describedby={hint} type="password" autoComplete="off" className="oc-input oc-input--mono" value={key}
          onChange={event => setKey(event.target.value)} spellCheck={false} autoFocus />}</Field>
      <div className="oc-row-actions">
        <Button type="submit" variant="primary" disabled={!key.trim() || save.isPending} aria-busy={save.isPending || undefined}>{t('owner.models.saveKey')}</Button>
        <Button onClick={() => { setEditing(false); setKey(''); }}>{t('ui.cancel')}</Button>
      </div>
    </form> : <div className="oc-row-actions">
      {choice.key_set ? <>
        <Button onClick={() => setEditing(true)}>{t('owner.models.replace')}</Button>
        <Button variant="quiet" onClick={() => remove.mutate()} disabled={remove.isPending}>{t('owner.models.remove')}</Button>
      </> : <Button onClick={() => setEditing(true)}><Plus aria-hidden="true" strokeWidth={1.75} />
        {choice.needs_key ? t('owner.models.addKey') : t('owner.models.addOptionalKey')}</Button>}
    </div>}
    <details className="oc-check">
      <summary>{choice.needs_key ? t('owner.models.check') : t('owner.models.checkAddress')}</summary>
      <div className="oc-check-body">
        {!choice.fixed_address && !editing && addressField}
        <Field label={t('owner.models.checkModel')} hint={t('owner.models.checkModelHint')}>{(id, hint) =>
          <input id={id} aria-describedby={hint} className="oc-input oc-input--mono" value={model} onChange={event => setModel(event.target.value)} spellCheck={false} />}</Field>
        <label className="oc-checkbox"><input type="checkbox" checked={live} onChange={event => setLive(event.target.checked)} />
          <span>{t('owner.models.live')}</span></label>
        {live && askable.length > 0 && <Field label={t('owner.models.checkRole')} hint={t('owner.models.checkRoleHint')}>{(id, hint) =>
          <select id={id} aria-describedby={hint} className="oc-input" value={askAs} onChange={event => setAskAs(event.target.value)}>
            {askable.map(name => <option key={name} value={name}>{roleLabel(t, name)}</option>)}</select>}</Field>}
        {missingKey && <p className="oc-note">{t('owner.models.keyFirst')}</p>}
        <Button onClick={() => test.mutate()} disabled={test.isPending || missingKey} aria-busy={test.isPending || undefined}>
          {test.isPending ? <LoaderCircle className="oc-spin" aria-hidden="true" strokeWidth={1.75} /> : <RefreshCw aria-hidden="true" strokeWidth={1.75} />}
          {t('owner.models.runCheck')}</Button>
        {steps && <Steps steps={steps} />}
      </div>
    </details>
    {message && <p role="status" className="oc-note">{message}</p>}
  </li>;
}

/** The providers a role can move to. The knowledge search moves only to the model it uses now, by the same name
 *, on the service the route it was shipped with is when that is OpenRouter or OpenAI, or the owner's own
 * OpenAI-compatible server: the server refuses any other (`model_portal.py` embedding_named_by). */
function choicesFor(state: ModelState, role: string): ProviderChoice[] {
  if (role !== 'embedding') return state.catalog;
  const [served, ...rest] = (state.roles.embedding ?? '').split(':');
  const named = rest.join(':');
  const service = served.startsWith('owner-')
    ? state.providers.find(item => !item.screen && item.models.includes(named))?.name ?? served.replace(/^owner-/, '')
    : served;
  return state.catalog.filter(item => item.id === 'compatible' || (item.id === service && ['openrouter', 'openai'].includes(service)));
}

function RoleChange({ state, onRestart }: { state: ModelState; onRestart: () => void }) {
  const t = useText();
  const [role, setRole] = useState(state.changeable_roles.includes('main') ? 'main' : state.changeable_roles[0] ?? 'main');
  const [provider, setProvider] = useState(() => {
    const choices = choicesFor(state, role);
    return (choices.find(choice => choice.key_set) ?? choices[0])?.id ?? '';
  });
  const [model, setModel] = useState('');
  const [address, setAddress] = useState('');
  const [windowSize, setWindow] = useState('');
  const [input, setInput] = useState('');
  const [output, setOutput] = useState('');
  const [error, setError] = useState('');
  const choice = state.catalog.find(item => item.id === provider);
  const ownNumbers = !!choice && !choice.fixed_address;
  // the knowledge search moves only to the model it embeds with now, so nothing needs embedding again; its window
  // and prices are the ones the agent already has for it.
  const embedding = role === 'embedding';
  const sameModel = (state.roles.embedding ?? '').split(':').slice(1).join(':');
  const choices = choicesFor(state, role);
  const pickRole = (next: string) => {
    setRole(next);
    const allowed = choicesFor(state, next);
    if (!allowed.some(item => item.id === provider)) setProvider(allowed[0]?.id ?? '');   // the one that names it first
  };
  const named = (embedding ? sameModel : model).trim();
  const change = useMutation({
    mutationFn: () => models.setRole(role, {
      provider, model: named, ...(choice && !choice.fixed_address && address.trim() ? { base_url: address.trim() } : {}),
      ...(windowSize && !embedding ? { window: Number(windowSize) } : {}),
      ...(ownNumbers && !embedding && input && output ? { prices: { input, output } } : {}) }),
    onSuccess: () => { setError(''); onRestart(); },
    onError: reason => setError(reason instanceof ApiError && reason.message ? reason.message : t(problemKey(reason))),
  });
  if (state.changeable_roles.length === 0) return null;
  return <Panel title={t('owner.models.change')} aside={<span className="oc-panel-note">{t('owner.models.changeNote')}</span>}>
    <form className="oc-form-grid" onSubmit={(event: FormEvent) => { event.preventDefault(); change.mutate(); }}>
      <Field label={t('owner.models.role')}>{id => <select id={id} className="oc-input" value={role} onChange={event => pickRole(event.target.value)}>
        {state.changeable_roles.map(name => <option key={name} value={name}>{roleLabel(t, name)}</option>)}</select>}</Field>
      <Field label={t('owner.models.provider')}>{id => <select id={id} className="oc-input" value={provider} onChange={event => setProvider(event.target.value)}>
        {choices.map(item => <option key={item.id} value={item.id}>{item.label}</option>)}</select>}</Field>
      <Field label={t('owner.models.model')} hint={t(embedding ? 'owner.models.sameModelHint' : 'owner.models.modelHint')}>{(id, hint) =>
        <input id={id} aria-describedby={hint} className="oc-input oc-input--mono" value={embedding ? sameModel : model} readOnly={embedding}
          onChange={event => setModel(event.target.value)} required spellCheck={false} />}</Field>
      {choice && !choice.fixed_address && <Field label={t('owner.models.address')}>{id =>
        <input id={id} className="oc-input oc-input--mono" value={address} placeholder={choice.key_address ?? choice.base_url ?? 'https://'}
          onChange={event => setAddress(event.target.value)} spellCheck={false} />}</Field>}
      {!embedding && <Field label={t('owner.models.window')} hint={t('owner.models.windowHint')}>{(id, hint) =>
        <input id={id} aria-describedby={hint} inputMode="numeric" className="oc-input" value={windowSize}
          onChange={event => setWindow(event.target.value.replace(/\D/g, ''))} />}</Field>}
      {ownNumbers && !embedding && <><Field label={t('owner.models.priceIn')}>{id => <input id={id} inputMode="decimal" className="oc-input" value={input}
        onChange={event => setInput(event.target.value)} />}</Field>
        <Field label={t('owner.models.priceOut')}>{id => <input id={id} inputMode="decimal" className="oc-input" value={output}
          onChange={event => setOutput(event.target.value)} />}</Field></>}
      {error && <p role="alert" className="oc-form-error oc-span">{error}</p>}
      <p className="oc-note oc-span">{embedding ? t('owner.models.sameModel', { model: sameModel }) : t('owner.models.untested')}</p>
      <div className="oc-row-actions oc-span"><Button type="submit" variant="primary" disabled={!named || change.isPending}
        aria-busy={change.isPending || undefined}>{change.isPending ? t('owner.models.checking') : t('owner.models.switch')}</Button></div>
    </form>
  </Panel>;
}

export function ModelsScreen() {
  const t = useText();
  const queries = useQueryClient();
  // The host stops half a second after a role change and the supervisor starts it on the new settings: an answer read more
  // than a second after the change, from a host that is not restarting, is the new one.
  const [since, setSince] = useState<number | null>(null);
  const restarting = since !== null;
  const [toast, setToast] = useState('');
  const state = useQuery({ queryKey: ['models'], queryFn: models.state, refetchInterval: restarting ? 2_000 : false, retry: restarting ? 30 : 1 });
  useEffect(() => {
    if (since !== null && state.data && !state.data.restarting && state.dataUpdatedAt > since + 1_000) {
      setSince(null); setToast(t('owner.models.restarted')); void queries.invalidateQueries();
    }
  }, [since, state.data, state.dataUpdatedAt, queries, t]);
  const data = state.data;
  // a provider the agent was shipped with and this server holds no key for is closed; the roles still on one
  // answer nothing yet. A role moved to a key of the owner's own leaves this list, so the banner goes with it; a role
  // this screen cannot move (the embedding role) is told apart, so the banner never asks for a move it would refuse.
  const closed = new Set(data?.keyless ?? []);
  const waiting = Object.entries(data?.roles ?? {}).flatMap(([role, target]) => {
    const [served] = (target ?? '').split(':');
    return closed.has(served) ? [{ role, label: `${roleLabel(t, role)} (${served})` }] : [];
  });
  const movable = waiting.filter(item => data?.changeable_roles.includes(item.role)).map(item => item.label);
  const fixed = waiting.filter(item => !data?.changeable_roles.includes(item.role)).map(item => item.label);
  return <>
    <PageHeader title={t('owner.nav.models')} subtitle={t('owner.models.subtitle')} />
    {state.isPending && <Skeleton rows={4} />}
    {state.isError && !restarting && <ErrorState title={t('owner.error.title')} description={t('owner.models.unavailable')} />}
    {restarting && <p role="status" className="oc-banner"><LoaderCircle className="oc-spin" aria-hidden="true" strokeWidth={1.75} />{t('owner.models.restarting')}</p>}
    {data && <div className="oc-stack">
      {waiting.length > 0 && <p role="status" className="oc-banner oc-banner--warning"><KeyRound aria-hidden="true" strokeWidth={1.75} />
        <span>{[movable.length === 1 ? t('owner.models.keylessOne', { role: movable[0] })
          : movable.length > 1 ? t('owner.models.keylessMany', { list: movable.join(', ') }) : '',
        ...fixed.map(role => t('owner.models.keylessFixed', { role }))].filter(Boolean).join(' ')}</span></p>}
      {data.set_aside && <p role="status" className="oc-banner oc-banner--warning"><CircleAlert aria-hidden="true" strokeWidth={1.75} />
        {t('owner.models.setAside', { list: Object.entries(data.set_aside).map(([role, target]) => `${roleLabel(t, role)}: ${target}`).join(', ') })}</p>}
      <Panel title={t('owner.models.roles')}>
        {Object.keys(data.roles).length === 0 ? <Nothing>{t('owner.models.noRoles')}</Nothing> : <div className="oc-table-wrap"><table className="oc-table">
          <thead><tr><th scope="col">{t('owner.models.role')}</th><th scope="col">{t('owner.models.model')}</th><th scope="col">{t('owner.models.where')}</th></tr></thead>
          <tbody>{Object.entries(data.roles).map(([role, target]) => {
            const [served] = (target ?? '').split(':');
            const provider = data.providers.find(item => item.name === served);
            return <tr key={role}><td>{roleLabel(t, role)}</td><td><span className="oc-mono">{target ?? '—'}</span></td>
              <td>{provider && closed.has(provider.name)
                ? <span className="oc-tone-warning">{t('owner.models.noKeyHere')}</span>
                : <span className="oc-mono">{provider?.base_url ?? ''}</span>}{provider && <span className="oc-cell-note">
                {provider.screen ? t('owner.models.yourKey') : t('owner.models.shipped')}</span>}</td></tr>;
          })}</tbody></table></div>}
      </Panel>
      <RoleChange state={data} onRestart={() => setSince(Date.now())} />
      <Panel title={t('owner.models.keys')} aside={<span className="oc-panel-note">{t('owner.models.keysNote')}</span>}>
        <ul className="oc-providers">{data.catalog.map(choice => <ProviderCard key={choice.id} choice={choice} state={data} />)}</ul>
      </Panel>
    </div>}
    {toast && <Toast message={toast} onDismiss={() => setToast('')} />}
  </>;
}
