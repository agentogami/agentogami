import { useRef, useState, type FormEvent } from 'react';
import { useQuery, useQueryClient } from '@tanstack/react-query';
import { RouteWriteError, operatorRoutingClient, type ChainTest, type RouteChain, type RouteChoice, type RouteLink, type RouteRole,
  type RouteVersion, type Routing } from '../api/operatorRoutingClient';
import { useApiAuthRevision } from '../hooks/useApiAuthRevision';
import { useLanguage, useText, type MessageKey } from '../i18n';
import { count, usd } from '../components/adminFormat';
import { Badge, Button, ConfirmDialog, Dialog, ErrorState, Field, Loader } from '../components/ui/primitives';
import './AdminRouting.css';

// The Models and keys page's model routing (hosts/admin_routing.py): the brain's roles with their chains (the model, then up to two
// fallbacks), an edit of one role in three clicks, a live test of a chain, and the earlier versions to use again. The judge and the
// embedding model are read-only, with the reason. A change applies to the next run; agents already built keep theirs.

const ROLE_WORDS: Record<string, MessageKey> = {
  main: 'admin.routing.role.main', client: 'admin.routing.role.client', summarizer: 'admin.routing.role.summarizer',
  judge: 'admin.routing.role.judge', embedding: 'admin.routing.role.embedding',
};
const REFUSALS: Record<string, MessageKey> = {
  stale: 'admin.routing.error.stale', person_required: 'admin.routing.error.person_required',
  no_revision: 'admin.routing.error.no_revision',
};
const NONE = '';
const KEY_ROLE: Record<string, MessageKey> = {
  main: 'admin.keys.role.main', client: 'admin.keys.role.client', summarizer: 'admin.keys.role.summarizer',
};
const short = (model: string) => model.split(':').slice(1).join(':') || model;

/** The sentence for a chain whose first model has no key: the model the role answers on until a key is set, or that none can. */
function keylessLine(t: ReturnType<typeof useText>, role: string, models: { model: string; key_ok: boolean | null }[]): string | null {
  if (!models.length || models[0].key_ok !== false) return null;
  const words = t(KEY_ROLE[role] ?? 'admin.routing.role.other');
  const next = models.find(link => link.key_ok !== false);
  return next ? t('admin.routing.noKeyFirst', { model: short(models[0].model), role: words, fallback: short(next.model) })
    : t('admin.routing.noKeyAny');
}

export function AdminRouting() {
  const revision = useApiAuthRevision();
  const t = useText();
  const routing = useQuery({ queryKey: ['admin-routing', revision], queryFn: ({ signal }) => operatorRoutingClient.read(signal),
    retry: false, refetchOnWindowFocus: false });
  return <section className="admin-routing" aria-labelledby="admin-routing-heading">
    <h2 id="admin-routing-heading">{t('admin.models.heading')}</h2>
    {routing.isLoading ? <Loader label={t('admin.routing.loading')} />
      : routing.isError || !routing.data ? <ErrorState title={t('admin.routing.errorTitle')} description={t('admin.routing.errorBody')}>
        <Button onClick={() => void routing.refetch()}>{t('admin.people.retry')}</Button></ErrorState>
        : <RoutingView data={routing.data} />}
  </section>;
}

function useRefusal() {
  const t = useText();
  return (failure: unknown) => {
    if (failure instanceof RouteWriteError && failure.refusals.length) return failure.refusals.map(item => item.message).join(' · ');
    if (failure instanceof RouteWriteError && failure.code && REFUSALS[failure.code]) return t(REFUSALS[failure.code]);
    return failure instanceof Error && failure.message ? failure.message : t('ui.couldNotFinishRetry');
  };
}

/** The route as saved now: the editable roles saved on this page, each as `{model, fallback}`. */
function savedRoles(data: Routing): Record<string, RouteChain> {
  const roles: Record<string, RouteChain> = {};
  for (const row of data.roles) if (row.editable && row.source === 'operator')
    roles[row.role] = { model: row.chain[0].model, fallback: row.chain.slice(1).map(link => link.model) };
  return roles;
}

function RoutingView({ data }: { data: Routing }) {
  const t = useText();
  const { language } = useLanguage();
  const queries = useQueryClient();
  const refusal = useRefusal();
  const [editing, setEditing] = useState<RouteRole | null>(null);
  const [history, setHistory] = useState(false);
  const [restoring, setRestoring] = useState<RouteVersion | null>(null);
  const [toFile, setToFile] = useState(false);
  const [notice, setNotice] = useState('');
  const refresh = () => {
    for (const key of ['admin-routing', 'admin-keys', 'admin-models']) void queries.invalidateQueries({ queryKey: [key] });
  };
  const day = (iso: string | null) => iso ? new Intl.DateTimeFormat(language, { day: 'numeric', month: 'short' }).format(new Date(iso)) : '';
  return <>
    <div className="admin-routing-head">
      <p className="ui-secondary">{data.source === 'operator' && data.revision
        ? t('admin.routing.revision', { n: count(language, data.revision), who: data.updated_by ?? t('admin.keys.someone'), day: day(data.updated_at) })
        : t('admin.routing.fromFile')}</p>
      {data.history.length > 0 && <Button variant="quiet" aria-expanded={history} onClick={() => setHistory(open => !open)}>
        {t('admin.routing.history')}</Button>}
    </div>
    <p className="ui-secondary">{t('admin.routing.note')}</p>
    <div className="ui-table-wrap"><table className="ui-table admin-routing-table" aria-label={t('admin.routing.table')}>
      <thead><tr>{(['role', 'chain', 'actions'] as const).map(column => <th scope="col" key={column}>{t(`admin.routing.col.${column}`)}</th>)}</tr></thead>
      <tbody>{data.roles.map(row => <tr key={row.role}>
        <th scope="row" data-label={t('admin.routing.col.role')}><span className="admin-routing-role">{t(ROLE_WORDS[row.role] ?? 'admin.routing.role.other')}
          {row.editable && row.source === 'operator' && <Badge tone="brand">{t('admin.routing.setHere')}</Badge>}</span></th>
        <td data-label={t('admin.routing.col.chain')}>
          <ChainList chain={row.chain} slots={row.editable ? data.max_fallbacks + 1 : 1} />
          {row.editable && keylessLine(t, row.role, row.chain) && <p className="admin-routing-keyless">{keylessLine(t, row.role, row.chain)}</p>}
          {!row.editable && <p className="ui-secondary">{t(row.reason === 'pinned_per_index' ? 'admin.routing.pinnedIndex' : 'admin.routing.pinnedJudge')}</p>}
          {row.role === 'client' && <p className="ui-secondary">{t('admin.routing.builtNote')}</p>}
        </td>
        <td data-label={t('admin.routing.col.actions')}>{row.editable && <div className="admin-routing-actions">
          <Button variant="secondary" onClick={() => setEditing(row)}>{t('admin.routing.edit')}</Button>
          <TestChain role={row.role} />
        </div>}</td>
      </tr>)}</tbody></table></div>
    {data.accounts_own_brain_model > 0 && <p className="ui-secondary">{t('admin.routing.ownBrain', { n: count(language, data.accounts_own_brain_model) })}</p>}
    {notice && <p role="status" className="admin-routing-notice">{notice}</p>}
    {history && <section className="admin-routing-history" aria-labelledby="admin-routing-history">
      <h3 id="admin-routing-history">{t('admin.routing.history')}</h3>
      <ul>{data.history.map(entry => <li key={entry.revision}>
        <div><strong>{t('admin.routing.version', { n: count(language, entry.revision) })}</strong>
          <span className="ui-secondary"> · {entry.updated_by ?? t('admin.keys.someone')} · {day(entry.updated_at)}</span>
          {entry.note && <span> · “{entry.note}”</span>}</div>
        <p className="ui-secondary admin-routing-summary">{Object.keys(entry.roles).length === 0 ? t('admin.routing.versionFile')
          : Object.entries(entry.roles).map(([role, chain]) => <span key={role}>{t(ROLE_WORDS[role] ?? 'admin.routing.role.other')}: <span dir="ltr">
            {[chain.model, ...chain.fallback].map(model => model.split(':').slice(1).join(':')).join(' → ')}</span> </span>)}</p>
        <Button variant="quiet" onClick={() => setRestoring(entry)}>{t('admin.routing.useAgain')}</Button>
      </li>)}</ul>
      {data.source === 'operator' && <Button variant="quiet" onClick={() => setToFile(true)}>{t('admin.routing.backToFile')}</Button>}
    </section>}
    {editing && <EditDialog row={editing} data={data} onClose={() => setEditing(null)}
      onSaved={(saved, role) => { setEditing(null); refresh();
        setNotice([t('admin.routing.saved'), ...[...new Set((saved.warnings ?? []).map(warning => warning.code === 'no_key'
          ? t('admin.routing.noKeyFirst', { model: short(warning.model), role: t(KEY_ROLE[role] ?? 'admin.routing.role.other'),
            fallback: short(warning.runs_on) })
          : t('admin.routing.smallerWindowSaved')))]].join(' ')); }} />}
    <ConfirmDialog open={restoring !== null} title={t('admin.routing.useAgainTitle', { n: count(language, restoring?.revision ?? 0) })}
      description={t('admin.routing.useAgainBody')} confirmLabel={t('admin.routing.useAgain')}
      onClose={() => setRestoring(null)} onConfirm={async () => {
        if (!restoring) return;
        try { await operatorRoutingClient.restore(restoring.revision, data.revision); } catch (failure) { throw new Error(refusal(failure)); }
        setNotice(t('admin.routing.restored', { n: count(language, restoring.revision) })); refresh();
      }} />
    <ConfirmDialog open={toFile} title={t('admin.routing.backToFileTitle')} description={t('admin.routing.backToFileBody')}
      confirmLabel={t('admin.routing.backToFile')} onClose={() => setToFile(false)} onConfirm={async () => {
        try { await operatorRoutingClient.save(data.revision, {}); } catch (failure) { throw new Error(refusal(failure)); }
        setNotice(t('admin.routing.backToFileDone')); refresh();
      }} />
  </>;
}

function ChainList({ chain, slots }: { chain: RouteLink[]; slots: number }) {
  const t = useText();
  const { language } = useLanguage();
  const items = [...chain.map(link => link as RouteLink | null), ...Array<null>(Math.max(0, slots - chain.length)).fill(null)];
  return <ol className="admin-routing-chain" aria-label={t('admin.routing.chain')}>{items.map((link, index) =>
    <li key={index}><span dir="ltr" className="admin-routing-link">
      <span className="admin-routing-n">{count(language, index + 1)}.</span>{' '}
      {link ? <><span className="admin-routing-model">{link.name}</span> <span className="admin-routing-provider">{link.provider}</span></>
        : <span className="ui-secondary" aria-label={t('admin.routing.noFallback')}>—</span>}
    </span>{link?.key_ok === false && <> <Badge tone="danger" mark>{t('admin.routing.noKey')}</Badge></>}</li>)}</ol>;
}

function TestChain({ role }: { role: string }) {
  const t = useText();
  const { language } = useLanguage();
  const refusal = useRefusal();
  const [busy, setBusy] = useState(false);
  const [result, setResult] = useState<{ test?: ChainTest; error?: string } | null>(null);
  const run = async () => {
    setBusy(true); setResult(null);
    try { setResult({ test: await operatorRoutingClient.test(role) }); }
    catch (failure) { setResult({ error: refusal(failure) }); }
    finally { setBusy(false); }
  };
  return <>
    <Button variant="quiet" disabled={busy} aria-busy={busy || undefined} onClick={() => void run()}>
      {busy ? t('ui.working') : t('admin.routing.test')}</Button>
    {result && <div className="admin-routing-result" role="status">
      {result.error ? <p>{result.error}</p> : <ol>{result.test?.links.map((link, index) => {
        const known = `admin.keys.outcome.${link.outcome}` as MessageKey;
        const outcome = t(known) === known ? link.outcome : t(known);
        return <li key={index}><span dir="ltr" className="admin-routing-model">{link.model.split(':').slice(1).join(':')}</span>{' '}
          {link.ok ? t('admin.routing.testOk', { ms: count(language, link.total_ms ?? 0) }) : t('admin.routing.testFailed', { outcome })}</li>;
      })}</ol>}
    </div>}
  </>;
}

function choiceLabel(language: string, choice: RouteChoice): string {
  const prices = choice.input_usd_per_mtok === null || choice.output_usd_per_mtok === null ? ''
    : ` · ${usd(language, choice.input_usd_per_mtok)} / ${usd(language, choice.output_usd_per_mtok)}`;
  return `${choice.name} · ${choice.provider} · ${count(language, choice.window)}${prices}`;
}


function EditDialog({ row, data, onClose, onSaved }: { row: RouteRole; data: Routing; onClose: () => void;
  onSaved: (saved: Routing, role: string) => void }) {
  const t = useText();
  const { language } = useLanguage();
  const refusal = useRefusal();
  const [chain, setChain] = useState<string[]>(() => [0, 1, 2].map(index => row.chain[index]?.model ?? NONE));
  const [note, setNote] = useState('');
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const inFlight = useRef(false);
  const windowOf = (model: string) => data.choices.find(choice => choice.model === model)?.window ?? null;
  const picked = chain.filter(Boolean);
  const smaller = chain.slice(1).map((model, index) => ({ model, index: index + 1 }))
    .filter(({ model }) => model && windowOf(model) !== null && windowOf(chain[0]) !== null && windowOf(model)! < windowOf(chain[0])!);
  const twice = picked.length !== new Set(picked).size;
  const keyOf = (model: string) => data.choices.find(choice => choice.model === model)?.key_ok ?? null;
  const keyless = keylessLine(t, row.role, picked.map(model => ({ model, key_ok: keyOf(model) })));
  const noKeyAtAll = picked.length > 0 && picked.every(model => keyOf(model) === false);
  const set = (index: number, model: string) => { setError(''); setChain(current => current.map((item, at) => at === index ? model : item)); };
  const save = async (event: FormEvent) => {
    event.preventDefault();
    if (inFlight.current || !chain[0] || twice || noKeyAtAll) return;
    inFlight.current = true; setBusy(true); setError('');
    try {
      const roles = { ...savedRoles(data), [row.role]: { model: chain[0], fallback: chain.slice(1).filter(Boolean) } };
      onSaved(await operatorRoutingClient.save(data.revision, roles, note.trim() || undefined), row.role);
    } catch (failure) { setError(refusal(failure)); }
    finally { inFlight.current = false; setBusy(false); }
  };
  const select = (index: number) => (id: string) => <select id={id} dir="ltr" value={chain[index]} disabled={index > 1 && !chain[1]}
    onChange={event => set(index, event.target.value)} {...(index === 0 ? { 'data-dialog-autofocus': true } : {})}>
    {index > 0 && <option value={NONE}>{t('admin.routing.none')}</option>}
    {data.choices.map(choice => <option key={choice.model} value={choice.model}>
      {choiceLabel(language, choice)}{choice.key_ok === false ? ` · ${t('admin.routing.choiceNoKey')}` : ''}</option>)}
  </select>;
  return <Dialog open title={t('admin.routing.editTitle', { role: t(ROLE_WORDS[row.role] ?? 'admin.routing.role.other') })}
    onClose={() => { if (!inFlight.current) onClose(); }}>
    <form className="admin-routing-form" onSubmit={save}>
      <Field label={t('admin.routing.model')}>{select(0)}</Field>
      <Field label={t('admin.routing.fallback', { n: count(language, 1) })}>{select(1)}</Field>
      <Field label={t('admin.routing.fallback', { n: count(language, 2) })}>{select(2)}</Field>
      <Field label={t('admin.routing.noteField')} hint={t('admin.routing.noteHint')}>{id =>
        <input id={id} maxLength={200} value={note} onChange={event => setNote(event.target.value)} />}</Field>
      {smaller.map(({ index }) => <p key={index} className="admin-routing-warning" role="note">
        {t('admin.routing.smallerWindow', { n: count(language, index) })}</p>)}
      {twice && <p className="admin-routing-warning" role="note">{t('admin.routing.twice')}</p>}
      {!twice && keyless && <p className="admin-routing-warning" role="note">{keyless}</p>}
      {row.role === 'client' && <p className="ui-secondary">{t('admin.routing.builtNote')}</p>}
      {error && <div role="alert" className="admin-routing-error"><p>{error}</p></div>}
      <div className="ui-actions">
        <Button disabled={busy} onClick={onClose}>{t('ui.cancel')}</Button>
        <Button type="submit" variant="primary" disabled={busy || !chain[0] || twice || noKeyAtAll} aria-busy={busy || undefined}>
          {busy ? t('ui.working') : t('admin.routing.save')}</Button>
      </div>
    </form>
  </Dialog>;
}
