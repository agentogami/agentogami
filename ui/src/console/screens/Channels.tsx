import { useEffect, useRef, useState, type FormEvent } from 'react';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { ArrowUpRight, Check, Copy, Plus } from 'lucide-react';
import { useText, type MessageKey } from '../../i18n';
import { Badge, Button, ErrorState, Field } from '../../components/ui/primitives';
import { consoleApi, owner, type MadeKey } from '../api';
import { Nothing, PageHeader, Panel, Skeleton, useFormat } from '../parts';

// The delivery file's limits (hosts/delivery_limits.py DeliveryLimits), each per window and address.
const limitNames: Record<string, MessageKey> = {
  session: 'owner.limit.session', messages: 'owner.limit.messages', completions: 'owner.limit.completions', feedback: 'owner.limit.feedback',
};

function CopyText({ text, label }: { text: string; label: string }) {
  const t = useText();
  const [done, setDone] = useState(false);
  const timer = useRef(0);
  useEffect(() => () => window.clearTimeout(timer.current), []);
  return <div className="oc-copy">
    <pre className="oc-code-block" dir="ltr"><code>{text}</code></pre>
    <Button onClick={() => { void navigator.clipboard?.writeText(text).then(() => {
      setDone(true); window.clearTimeout(timer.current); timer.current = window.setTimeout(() => setDone(false), 1500); }); }}
      aria-label={label}>{done ? <Check aria-hidden="true" strokeWidth={1.75} /> : <Copy aria-hidden="true" strokeWidth={1.75} />}
      {done ? t('owner.channels.copied') : t('owner.channels.copy')}</Button>
  </div>;
}

function ApiKeys() {
  const t = useText();
  const f = useFormat();
  const queries = useQueryClient();
  const keys = useQuery({ queryKey: ['owner-keys'], queryFn: owner.keys });
  const [name, setName] = useState('');
  const [made, setMade] = useState<MadeKey | null>(null);
  const [error, setError] = useState('');
  const create = useMutation({
    mutationFn: () => owner.createKey(name.trim()),
    onSuccess: key => { setMade(key); setName(''); setError(''); void queries.invalidateQueries({ queryKey: ['owner-keys'] });
      void queries.invalidateQueries({ queryKey: ['channels'] }); },
    onError: () => setError(t('owner.channels.keyFailed')),
  });
  const revoke = useMutation({
    mutationFn: (id: string) => owner.revokeKey(id),
    onSuccess: () => { void queries.invalidateQueries({ queryKey: ['owner-keys'] }); void queries.invalidateQueries({ queryKey: ['channels'] }); },
  });
  const live = (keys.data?.keys ?? []).filter(key => !key.revoked_at);
  return <div className="oc-keys">
    <form className="oc-key-form" onSubmit={(event: FormEvent) => { event.preventDefault(); if (name.trim()) create.mutate(); }}>
      <Field label={t('owner.channels.keyName')} hint={t('owner.channels.keyNameHint')}>{(id, hint) =>
        <input id={id} aria-describedby={hint} className="oc-input" value={name} maxLength={64} onChange={event => setName(event.target.value)} />}</Field>
      <Button type="submit" variant="primary" disabled={!name.trim() || create.isPending} aria-busy={create.isPending || undefined}>
        <Plus aria-hidden="true" strokeWidth={1.75} />{t('owner.channels.createKey')}</Button>
    </form>
    {error && <p role="alert" className="oc-form-error">{error}</p>}
    {made && <div className="oc-made" role="status">
      <p>{t('owner.channels.made', { name: made.name })}</p>
      <CopyText text={made.key} label={t('owner.channels.copyKey')} />
      <p className="oc-note">{t('owner.channels.madeNote')}</p>
    </div>}
    {keys.isPending ? <Skeleton rows={1} /> : live.length === 0 ? <Nothing>{t('owner.channels.noKeys')}</Nothing>
      : <div className="oc-table-wrap"><table className="oc-table">
        <thead><tr><th scope="col">{t('owner.channels.keyName')}</th><th scope="col">{t('owner.channels.key')}</th>
          <th scope="col">{t('owner.channels.created')}</th><th scope="col"><span className="oc-visually-hidden">{t('owner.channels.actions')}</span></th></tr></thead>
        <tbody>{live.map(key => <tr key={key.id}><td>{key.name}</td><td><span className="oc-mono">ak_…{key.hint}</span></td>
          <td>{f.when(key.created_at)}</td>
          <td className="oc-end"><Button variant="quiet" onClick={() => revoke.mutate(key.id)} disabled={revoke.isPending}>{t('owner.channels.revoke')}</Button></td></tr>)}</tbody>
      </table></div>}
  </div>;
}

export function ChannelsScreen() {
  const t = useText();
  const f = useFormat();
  const channels = useQuery({ queryKey: ['channels'], queryFn: consoleApi.channels });
  const data = channels.data;
  const origin = window.location.origin;
  return <>
    <PageHeader title={t('owner.nav.channels')} subtitle={t('owner.channels.subtitle')} />
    {channels.isError && <ErrorState title={t('owner.error.title')} description={t('owner.error.body')} />}
    {channels.isPending && <Skeleton rows={3} />}
    {data && <div className="oc-stack">
      <Panel title={t('owner.channels.chat')} aside={data.chat_page ? <Badge tone="success" mark>{t('owner.channels.on')}</Badge> : <Badge>{t('owner.channels.off')}</Badge>}>
        <p className="oc-text">{t('owner.channels.chatBody')}</p>
        {data.chat_page ? <><CopyText text={`${origin}${data.chat_page.path}`} label={t('owner.channels.copyLink')} />
          <a href={data.chat_page.path} target="_blank" rel="noopener" className="ui-button ui-button--secondary oc-fit">
            {t('owner.channels.openChat')}<ArrowUpRight aria-hidden="true" strokeWidth={1.75} /></a></>
          : <p className="oc-note">{t('owner.channels.chatOff')}</p>}
      </Panel>
      <Panel title={t('owner.channels.widget')} aside={data.widget ? <Badge tone="success" mark>{t('owner.channels.on')}</Badge> : <Badge>{t('owner.channels.off')}</Badge>}>
        <p className="oc-text">{t('owner.channels.widgetBody')}</p>
        {data.widget ? <>
          <CopyText text={`<script src="${origin}${data.widget.script_path}" data-key="${data.widget.public_key}" async></script>`} label={t('owner.channels.copySnippet')} />
          <div className="oc-facts">
            <div className="oc-fact"><span className="oc-fact-label">{t('owner.channels.sites')}</span>
              <span className="oc-sites">{data.widget.allowed_origins.map(site => <span key={site} className="oc-mono">{site}</span>)}</span></div>
            <div className="oc-fact"><span className="oc-fact-label">{t('owner.channels.session')}</span>
              <span className="oc-fact-value">{t('owner.channels.hours', { count: f.number(data.widget.session_ttl_s / 3600, 1) })}</span></div>
          </div>
          <p className="oc-note">{t('owner.channels.sitesNote')}</p>
        </> : <p className="oc-note">{t('owner.channels.widgetOff')}</p>}
      </Panel>
      <Panel title={t('owner.channels.api')} aside={data.api ? <Badge tone="success" mark>{t('owner.channels.on')}</Badge> : <Badge>{t('owner.channels.off')}</Badge>}>
        <p className="oc-text">{t('owner.channels.apiBody')}</p>
        {data.api ? <>
          <CopyText label={t('owner.channels.copyExample')} text={`curl ${origin}${data.api.chat_completions} \\\n  -H "Authorization: Bearer $AGENT_KEY" -H "Content-Type: application/json" \\\n  -d '{"user": "customer-1", "messages": [{"role": "user", "content": "Hello"}]}'`} />
          <ApiKeys />
          <p className="oc-note">{t('owner.channels.userNote')}{data.docs && <> · <a href={data.docs} className="oc-panel-link">{t('owner.channels.docs')}</a></>}</p>
        </> : <p className="oc-note">{t('owner.channels.apiOff')}</p>}
      </Panel>
      {data.limits && <Panel title={t('owner.channels.limits')}>
        <div className="oc-facts oc-facts--flush">{Object.entries(data.limits).filter(([name]) => name in limitNames).map(([name, value]) => <div key={name} className="oc-fact">
          <span className="oc-fact-label">{t(limitNames[name])}</span>
          <span className="oc-fact-value">{t('owner.channels.perWindow', { count: f.number(value), seconds: f.number(data.limits!.window_s ?? 60) })}</span></div>)}</div>
        <p className="oc-note">{t('owner.channels.limitsNote')}</p>
      </Panel>}
    </div>}
  </>;
}
