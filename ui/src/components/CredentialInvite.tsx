/** 05.56: "send to my developer". Makes a single-use link (24 hours, revocable) that opens only this write-only card for
 * someone with no account. The link is shown once, in this component's memory only (it is never stored or listed again);
 * the list below shows each link's state and lets the client withdraw an unused one. */
import { useEffect, useRef, useState } from 'react';
import { ApiFixError } from '../api/client';
import type { ConnectionNeed } from '../api/credentialClient';
import { listInvites, makeInvite, withdrawInvite, type Invite, type MadeInvite } from '../api/credentialHelpClient';
import { useApiAuthRevision } from '../hooks/useApiAuthRevision';
import { useLanguage, useScopeAttributes, useText, type MessageKey } from '../i18n';
import { Button, Field } from './ui/primitives';
import './CredentialHelp.css';

export function CredentialInvite({ need, addressNeeded = false }: { need: ConnectionNeed; addressNeeded?: boolean }) {
  const t = useText();
  const scope = useScopeAttributes();
  const { language } = useLanguage();
  const revision = useApiAuthRevision();
  const [opened, setOpened] = useState(false);
  const [label, setLabel] = useState('');
  const [made, setMade] = useState<MadeInvite | null>(null);
  const [invites, setInvites] = useState<Invite[] | null>(null);
  const [busy, setBusy] = useState(false);
  const [message, setMessage] = useState('');
  const [copied, setCopied] = useState(false);
  const alive = useRef(true);
  const controller = useRef<AbortController | null>(null);
  const identity = JSON.stringify([revision, need.ref]);
  useEffect(() => { alive.current = true; return () => { alive.current = false; controller.current?.abort(); }; }, []);
  useEffect(() => {  // another credential or another person: nothing of the last link may stay on screen
    setMade(null); setInvites(null); setMessage(''); setCopied(false); setLabel('');
  }, [identity]);
  async function refresh() {
    const next = new AbortController(); controller.current?.abort(); controller.current = next;
    try {
      const rows = await listInvites(need.ref, next.signal);
      if (alive.current && !next.signal.aborted) setInvites(rows);
    } catch { if (alive.current && !next.signal.aborted) { setInvites([]); setMessage(t('invite.listFailed')); } }
  }
  useEffect(() => { if (opened) void refresh(); }, [opened, identity]);
  async function make() {
    if (busy || addressNeeded) return;
    setBusy(true); setMessage(''); setCopied(false);
    const next = new AbortController(); controller.current?.abort(); controller.current = next;
    try {
      const link = await makeInvite(need, label, language === 'fa' ? 'fa' : 'en', next.signal);
      if (alive.current && !next.signal.aborted) { setMade(link); setLabel(''); }
      await refresh();
    } catch (reason) {
      if (alive.current && !next.signal.aborted) setMessage(reason instanceof ApiFixError && reason.status === 429 ? t('invite.tooMany') : t('invite.failed'));
    } finally { if (alive.current) setBusy(false); }
  }
  async function withdraw(id: string) {
    const next = new AbortController(); controller.current?.abort(); controller.current = next;
    setMessage('');
    try {
      await withdrawInvite(id, next.signal);
      if (made?.invite_id === id) setMade(null);
    } catch { if (alive.current && !next.signal.aborted) setMessage(t('invite.withdrawFailed')); }
    await refresh();
  }
  const url = made ? `${location.origin}${made.path}` : '';
  return <details className="credential-invite" onToggle={event => setOpened((event.target as HTMLDetailsElement).open)} {...scope}>
    <summary>{t('invite.title')}</summary>
    <p className="credential-invite-note">{t('invite.explain')}</p>
    <Field label={t('invite.for')}>{id =>
      <input id={id} dir="auto" value={label} maxLength={80} onChange={event => setLabel(event.target.value)} />}</Field>
    {addressNeeded && <p className="credential-invite-note" role="status">{t('invite.needsAddress')}</p>}
    <div><Button onClick={() => void make()} disabled={busy || addressNeeded}>{busy ? t('invite.making') : t('invite.make')}</Button></div>
    {message && <p role="alert">{message}</p>}
    {made && <div className="credential-invite-link">
      <Field label={t('invite.link')}>{id => <input id={id} readOnly value={url} onFocus={event => event.target.select()} />}</Field>
      <Button onClick={() => { void navigator.clipboard.writeText(url).then(() => setCopied(true), () => setCopied(false)); }}>
        {copied ? t('guide.copied') : t('invite.copyLink')}</Button>
      <p className="credential-invite-note">{t('invite.warning')} {t('invite.shownOnce')}</p></div>}
    {invites && <><h3>{t('invite.list')}</h3>
      {invites.length === 0 ? <p className="credential-invite-note">{t('invite.none')}</p> :
        <ul>{invites.map((row, index) => <li key={row.invite_id}>
          <span dir="auto">{row.label || `#${invites.length - index}`}</span>
          <span className="credential-invite-state">{t(`invite.state.${row.state}` as MessageKey)}</span>
          {row.state === 'live' && <Button variant="quiet" aria-label={t('invite.withdrawLabel', { n: invites.length - index })}
            onClick={() => void withdraw(row.invite_id)}>{t('invite.withdraw')}</Button>}
        </li>)}</ul>}</>}
  </details>;
}
