/** "Email my team when this agent waits", in a live agent's rules view of the Inbox. Off by default; a signed-in staff member
 * picks the mail account card it is sent from and the team's address, which must be on that card's list of allowed recipients.
 * A notice names the agent and links to the Inbox, nothing else. */
import { useEffect, useState } from 'react';
import { useQuery } from '@tanstack/react-query';
import { liveNoticesClient } from '../api/liveNoticesClient';
import { Button, Field, Loader } from './ui/primitives';
import { useText } from '../i18n';

export function LiveNotices({ workspaceId }: { workspaceId: string }) {
  const t = useText();
  const read = useQuery({ queryKey: ['live-notices', workspaceId], queryFn: ({ signal }) => liveNoticesClient.read(workspaceId, signal),
    retry: false });
  const [on, setOn] = useState(false);
  const [account, setAccount] = useState('');
  const [address, setAddress] = useState('');
  const [busy, setBusy] = useState(false);
  const [message, setMessage] = useState<{ text: string; alert: boolean } | null>(null);
  useEffect(() => {
    if (!read.data) return;
    setOn(read.data.on);
    setAccount(read.data.account ?? read.data.accounts[0]?.ref ?? '');
    setAddress(read.data.address ?? '');
  }, [read.data]);
  if (read.isLoading) return <Loader label={t('inbox.notices.loading')} />;
  if (read.isError || !read.data) return null;
  const accounts = read.data.accounts;
  const save = async () => {
    setBusy(true); setMessage(null);
    try {
      const result = await liveNoticesClient.save(workspaceId, on ? { on, account, address: address.trim() } : { on: false });
      if (result.kind === 'saved') {
        setMessage({ text: t(on ? 'inbox.notices.savedOn' : 'inbox.notices.savedOff'), alert: false });
        void read.refetch();
      } else {
        const known = { not_allowed: 'inbox.notices.notAllowed', no_account: 'inbox.notices.noAccount', incomplete: 'inbox.notices.incomplete' } as const;
        const code = result.code ?? '';
        setMessage({ text: t(code in known ? known[code as keyof typeof known] : 'inbox.notices.failed'), alert: true });
      }
    } catch {
      setMessage({ text: t('inbox.notices.failed'), alert: true });
    } finally {
      setBusy(false);
    }
  };
  return <section className="live-notices" aria-label={t('inbox.notices.title')}>
    <h3>{t('inbox.notices.title')}</h3>
    <p className="ui-secondary">{t('inbox.notices.help')}</p>
    {accounts.length === 0 && !read.data.on ? <p className="ui-secondary">{t('inbox.notices.noAccount')}</p> : <>
      <label className="live-notices-switch"><input type="checkbox" checked={on} disabled={busy}
        onChange={event => setOn(event.target.checked)} /> {t('inbox.notices.on')}</label>
      {on && <>
        <Field label={t('inbox.notices.account')}>{id => <select id={id} value={account} disabled={busy}
          onChange={event => setAccount(event.target.value)}>
          {accounts.map(item => <option key={item.ref} value={item.ref}>{item.ref}</option>)}
        </select>}</Field>
        <Field label={t('inbox.notices.address')} hint={t('inbox.notices.addressHint')}>{(id, hint) => <input id={id}
          aria-describedby={hint} type="email" dir="ltr" maxLength={254} value={address} disabled={busy}
          onChange={event => setAddress(event.target.value)} />}</Field>
      </>}
      <div className="ui-actions"><Button variant="primary" disabled={busy || (on && (!account || !address.trim()))}
        aria-busy={busy || undefined} onClick={() => void save()}>{t('inbox.notices.save')}</Button></div>
    </>}
    {message && <p role={message.alert ? 'alert' : 'status'} className={message.alert ? 'live-desk-error' : 'ui-secondary'}>{message.text}</p>}
  </section>;
}
