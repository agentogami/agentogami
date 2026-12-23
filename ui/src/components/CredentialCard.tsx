/** 04.88 / D148,D153: secret values go directly to the write-only card route. */
import { useEffect, useRef, useState, type ReactNode } from 'react';
import { AddressNotPublic, addressWords, connectionNeed, credentialMatches, databaseOf, destinationWords, keyDestination, listCredentials, mailDestination, mcpSignInName, readCredentialMetadata, setDedicated, storeCredential, testCredential, typedDatabase } from '../api/credentialClient';
import type { ConnectionNeed, CredentialMetadata, DatabaseDestination, MailDestination } from '../api/credentialClient';
import { useApiAuthRevision } from '../hooks/useApiAuthRevision';
import { useText, type MessageKey } from '../i18n';
import { Badge, Button, Card, Field } from './ui/primitives';
import { CredentialGuide } from './CredentialGuide';
import { CredentialInvite } from './CredentialInvite';
import { McpSignIn } from './McpSignIn';
import '../chat/bidi.css';

class LoginIncomplete extends Error {}
const helperEntered = (row: { entered_by?: string | null }) => typeof row.entered_by === 'string' && row.entered_by.startsWith('helper:');

/** Re-score 2026-12-02, item 5: the card speaks plainly (Save the key, Check it works, Not saved yet; no credential ref) in the person's
 * language, and `extra` holds the card's secondary action (the Skip of the source it asks for), so one key is one card. */
export function CredentialCard({ need, withdrawn = false, extra = null }: { need: unknown; withdrawn?: boolean; extra?: ReactNode }) {
  const revision = useApiAuthRevision();
  const t = useText();
  const parsed = connectionNeed(need);
  if (!parsed) return <p role="alert">The credential request is invalid. Ask for a new connection card.</p>;
  // the host withdrew the card (the draft no longer uses this connection): nothing to enter, and no form to fill in
  if (withdrawn) return <Card aria-label="Write-only credential card">
    <h2 dir="auto" className="bidi-auto">{parsed.service}</h2>
    <p role="status"><Badge>{t('credential.withdrawn')}</Badge> {t('credential.withdrawnNote')}</p>
  </Card>;
  // a connected MCP server that asks for a sign-in has no value to enter: its card is a Sign in button
  const signIn = mcpSignInName(parsed);
  if (signIn) return <McpSignIn key={JSON.stringify([revision, parsed])} name={signIn} />;
  return <CurrentCredential key={JSON.stringify([revision, parsed])} need={parsed} extra={extra} />;
}

function CurrentCredential({ need, extra }: { need: ConnectionNeed; extra: ReactNode }) {
  const t = useText();
  const value = useRef<HTMLInputElement>(null);   // the key, or a database login's password
  const user = useRef<HTMLInputElement>(null);    // a database login's user name
  const alive = useRef(false);
  const active = useRef<AbortController | null>(null);
  const [current, setCurrent] = useState<CredentialMetadata | null>(null);
  const [loading, setLoading] = useState(true);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const [message, setMessage] = useState('');
  const [works, setWorks] = useState(false);
  // what the last read said, kept while an action reads again, so the card does not ask for a saved key in between
  const [saved, setSaved] = useState(false);
  const [metadata, setMetadata] = useState<string | null>(null);
  const [mail, setMail] = useState<MailForm>(() => mailForm(need.kind === 'smtp' ? need.destination : null));
  // a database card that names no address asks the client for it, beside the login. a card whose login is stored
  // shows the stored address, editable by the client, whatever the request names (never with a bastion route, which only a
  // request carries)
  const database = need.kind === 'postgresql' || need.kind === 'mysql' ? need.kind : null;
  const [stored, setStored] = useState<DatabaseDestination | null>(null);
  const typed = database && !databaseOf(need)?.ssh && !stored?.ssh && (!need.destination || stored) ? database : null;
  const [address, setAddress] = useState<AddressForm>(() => addressForm(null, database));
  const matches = current !== null && credentialMatches(need, current);
  // the stored login was entered for another address than the one this request names
  const movedDb = !matches && current !== null && current.kind === database && !!current.destination && !!databaseOf(need);
  // the stored key was entered for another address than the one this card shows now
  const moved = !matches && current !== null && need.kind === 'http' && keyDestination(current.destination) !== null
    && keyDestination(need.destination) !== null;

  async function reload(signal: AbortSignal) {
    const rows = await listCredentials(signal);
    const found = rows.find(row => row.ref === need.ref) || null;
    if (alive.current && !signal.aborted) {
      setCurrent(found); setLoading(false); setSaved(found !== null && credentialMatches(need, found));
      if (need.kind === 'smtp' && found?.kind === 'smtp' && found.destination) setMail(mailForm(found.destination));
      if (database && found?.kind === database && found.destination) {
        setStored(found.destination as DatabaseDestination); setAddress(addressForm(found.destination as DatabaseDestination, database));
      }
      if (found?.verified_read_only_at && credentialMatches(need, found)) setMessage('');
    }
    return found;
  }
  useEffect(() => {
    alive.current = true;
    const controller = new AbortController(); active.current = controller;
    void reload(controller.signal).catch(() => {
      if (alive.current && !controller.signal.aborted) setError('Credential metadata could not be loaded. Reload and try again.');
    });
    return () => { alive.current = false; active.current?.abort(); clearEntry(); };
  }, []);

  /** Empties the secret fields and returns what they held. */
  function clearEntry() {
    const entry = { user: user.current?.value || '', value: value.current?.value || '' };
    if (user.current) user.current.value = '';
    if (value.current) value.current.value = '';
    return entry;
  }

  async function perform(kind: 'store' | 'test' | 'metadata' | 'dedicated', flag = false) {
    if (loading || busy || (kind !== 'store' && !matches)) return;
    const controller = new AbortController(); active.current?.abort(); active.current = controller;
    setBusy(true); setError(''); setMessage(''); setWorks(false); setMetadata(null);
    setCurrent(null); setLoading(true);
    try {
      let actionMetadata: string | null = null;
      let passed = false;
      if (kind === 'store') {
        // The only copy is this short-lived request local; no React/cache/store.
        const entry = clearEntry();
        // a database user may have no password: the user name alone is then the login
        if (database && !entry.user.trim()) throw new LoginIncomplete();
        if (!database && !entry.value.trim()) throw new Error('Empty credential');
        // a database login is one value, as the developer link's page makes it (hosts/credential_invites.helper_value)
        const secret = database ? JSON.stringify({ user: entry.user, password: entry.value.trim() ? entry.value : '' }) : entry.value;
        let entered: MailDestination | DatabaseDestination | undefined;
        if (typed) {
          // the client's own entry of the database's address; the designer never fills it
          const checked = typedDatabase(address, typed);
          if (!checked) throw new Error('Database address incomplete');
          entered = checked;
        } else if (need.kind === 'smtp') {
          // the client's own entry of the mail account; the designer never fills it
          const checked = mailDestination(mailOf(mail));
          if (!checked) throw new Error('Mail account incomplete');
          entered = checked;
        }
        await storeCredential(need, secret, current?.revision ?? null, controller.signal, entered);
      } else if (kind === 'dedicated') {
        // the client's own word, sent as its own call (no value). The designer has no way to say it.
        await setDedicated(need.ref, current!.revision, current!.dedicated_mark ?? 0, flag, controller.signal);
      } else if (kind === 'test') {
        const result = await testCredential(need.ref, current!.revision, controller.signal);
        passed = result.ok === true;
        if (alive.current && !controller.signal.aborted && !result.ok) setMessage(typeof result.message === 'string' && result.message.trim()
          ? result.message : 'Connection test failed or was inconclusive. Check the credential and destination.');
      } else {
        const result = await readCredentialMetadata(need.ref, current!.revision, controller.signal);
        if (alive.current && !controller.signal.aborted) {
          if (!result.ok || result.untrusted !== true) throw new Error('Metadata unavailable');
          actionMetadata = JSON.stringify(result.metadata, null, 2);
        }
      }
      const refreshed = await reload(controller.signal);
      if (kind !== 'store' && (!refreshed || refreshed.revision !== current!.revision || !credentialMatches(need, refreshed))) {
        throw new Error('Credential changed during the action');
      }
      if (alive.current && !controller.signal.aborted) { setMetadata(actionMetadata); setWorks(passed); }
    } catch (failure) {
      if (alive.current && !controller.signal.aborted) {
        setCurrent(null); setLoading(true); setMetadata(null);
        setError(kind === 'store' ? (need.kind === 'smtp' && !mailDestination(mailOf(mail))
          ? 'Fill in the mail server, port, sender address and at least one allowed recipient, then save again.'
          : failure instanceof LoginIncomplete ? t('credential.loginIncomplete')
          : typed && !typedDatabase(address, typed) ? t('credential.databaseIncomplete')
          : failure instanceof AddressNotPublic ? t('credential.addressNotPublic')
          : 'Saving was not confirmed. Reload and try again.') : 'The connection action failed. Reload and try again.');
      }
    } finally { if (alive.current && !controller.signal.aborted) setBusy(false); }
  }
  function retry() {
    const controller = new AbortController(); active.current?.abort(); active.current = controller;
    setError(''); setMessage(''); setWorks(false); setLoading(true); setCurrent(null); setMetadata(null);
    void reload(controller.signal).catch(() => {
      if (alive.current && !controller.signal.aborted) setError('Credential metadata could not be loaded. Reload and try again.');
    });
  }
  // slice 13: the card mixes the person's language with English lines; each paragraph takes the direction of its own words
  const database_ = need.kind === 'postgresql' || need.kind === 'mysql';
  return <Card aria-label="Write-only credential card" className="credential-card" data-ref={need.ref}>
    <h2 dir="auto" className="bidi-auto">{need.service}</h2>
    {need.scope && <p dir="auto" className="bidi-auto">{t('key.scope', { scope: need.scope })}</p>}
    {databaseOf(need) && <p>Database destination: {databaseOf(need)!.host}:{databaseOf(need)!.port} / {databaseOf(need)!.database} / {databaseOf(need)!.schema}</p>}
    {databaseOf(need)?.ssh && <p>Bastion: {databaseOf(need)!.ssh!.bastion_host}:{databaseOf(need)!.ssh!.bastion_port}; SSH credential ref: {databaseOf(need)!.ssh!.credential}</p>}
    {/* where the key goes, as the host normalised it; a key entered for another address is asked for again */}
    {keyDestination(need.destination) && <p>{t('origin' in keyDestination(need.destination)! ? 'credential.sentTo' : 'credential.toolReaches')}{' '}
      <bdi dir="ltr">{destinationWords(keyDestination(need.destination)!)}</bdi></p>}
    {!loading && moved &&
      <p role="alert">{t('credential.movedFrom')} <bdi dir="ltr">{destinationWords(keyDestination(current!.destination)!)}</bdi>. {t('credential.movedTo')} <bdi dir="ltr">{destinationWords(keyDestination(need.destination)!)}</bdi>. {t('credential.enterAgain')}</p>}
    {need.kind === 'smtp' && <MailAccountFields form={mail} onChange={setMail} disabled={loading || busy} />}
    {!loading && movedDb && <p role="alert">{t('credential.dbMoved', { stored: addressWords(current!.destination as DatabaseDestination),
      requested: addressWords(databaseOf(need)!) })}</p>}
    {!loading && current && matches && !need.destination && stored &&
      <p role="status">{t('credential.storedFor', { address: addressWords(stored) })}</p>}
    {typed && <DatabaseAddressFields form={address} onChange={setAddress} disabled={loading || busy} />}
    <p>{t(saved ? (database ? 'key.replaceLogin' : 'key.replace') : database ? 'key.enterLogin' : need.kind === 'smtp' ? 'key.enterMail' : 'key.enter')}</p>
    {need.kind === 'smtp' && <p>{t('credential.smtpLive')}</p>}
    {need.kind !== 'smtp' && <CredentialGuide need={need} />}
    {loading && !error && <p role="status">{t('key.loading')}</p>}
    {error && <p role="alert">{error}</p>}
    {error && <Button onClick={retry} disabled={busy}>{t('key.reload')}</Button>}
    {!loading && current && !matches && !moved && !movedDb && <p role="alert">{t('key.mismatch')}</p>}
    {database && <Field label={t('credential.userName')}>{id =>
      <input id={id} ref={user} dir="ltr" autoComplete="off" autoCapitalize="off" spellCheck={false} disabled={loading || busy} />}</Field>}
    <Field label={t(database ? 'credential.password' : 'key.value')} hint={t(database ? 'credential.passwordHint' : 'credential.valueHint')}>{(id, hint) =>
      <input id={id} aria-describedby={hint} ref={value} type="password" autoComplete="new-password" disabled={loading || busy} />}</Field>
    <div className="ui-actions credential-actions">
      <Button variant="primary" onClick={() => void perform('store')} disabled={loading || busy}>{t('key.save')}</Button>
      <Button onClick={() => void perform('test')} disabled={!matches || loading || busy}>{t('key.check')}</Button>
      {extra}
    </div>
    {(need.kind === 'postgresql' || need.kind === 'mysql') && <Button onClick={() => void perform('metadata')} disabled={!matches || loading || busy}>Read database metadata</Button>}
    {(need.kind === 'postgresql' || need.kind === 'mysql') && !loading && current && matches && <>
      <label><input type="checkbox" checked={current.dedicated === true}
        disabled={busy || helperEntered(current)}
        onChange={event => void perform('dedicated', event.target.checked)} /> This database belongs only to this client</label>
      <p>{helperEntered(current)
        ? 'A helper entered this login, so you cannot tick this box for it. Enter the login yourself on this card, then tick it.'
        : 'Tick this only if every row in it is yours. The agent can then use queries that need no tenant filter; a query for your customers must still name the signed-in customer. Only you can tick it, storing a new credential clears it, and a query that needs it stops building if you untick it.'}</p></>}
    {!loading && current && matches && <p role="status">{!database_ ? t('key.saved') : current.verified_read_only_at
      ? 'Read-only verified by the trusted probe.' : 'Stored; read-only verification pending.'}</p>}
    {!loading && !current && !error && <p>{t('key.notSaved')}</p>}
    {message && <p role="status">{message}</p>}
    {works && <p role="status"><Badge mark tone="success">{t('key.works')}</Badge></p>}
    {metadata !== null && <><h3>Database metadata (untrusted)</h3><pre>{metadata}</pre></>}
    {/* a helper's link opens a card with a fixed address: on a card the client types the address on, the link carries what is
        in the fields, and is made only once they are a valid address (the component stays mounted, so a made link is not lost) */}
    {need.kind !== 'smtp' && <CredentialInvite need={typed ? { ...need, ...(typedDatabase(address, typed) ? { destination: typedDatabase(address, typed)! } : {}) } : need}
      addressNeeded={typed !== null && typedDatabase(address, typed) === null} />}
  </Card>;
}

/** the mail account's settings as the client types them (all text until saved). */
type MailForm = { host: string; port: string; security: 'starttls' | 'tls'; sender: string; username: string; recipients: string };

function mailForm(destination: unknown): MailForm {
  const found = mailDestination(destination);
  return found ? { host: found.host, port: String(found.port), security: found.security, sender: found.sender,
    username: found.username ?? '', recipients: found.allowed_recipients.join('\n') }
    : { host: '', port: '587', security: 'starttls', sender: '', username: '', recipients: '' };
}

function mailOf(form: MailForm): MailDestination {
  const recipients = form.recipients.split(/[\n,;]+/).map(item => item.trim()).filter(Boolean);
  return { host: form.host.trim(), port: Number(form.port), security: form.security, sender: form.sender.trim(),
    ...(form.username.trim() ? { username: form.username.trim() } : {}), allowed_recipients: recipients };
}

function MailAccountFields({ form, onChange, disabled }: { form: MailForm; onChange: (form: MailForm) => void; disabled: boolean }) {
  const set = (key: keyof MailForm) => (event: { target: { value: string } }) => onChange({ ...form, [key]: event.target.value });
  return <fieldset className="credential-mail" disabled={disabled}>
    <legend>Mail account</legend>
    <Field label="Mail server (SMTP)" hint="For example smtp.yourprovider.com">{(id, hint) =>
      <input id={id} aria-describedby={hint} value={form.host} onChange={set('host')} autoComplete="off" />}</Field>
    <Field label="Port" hint="587 with STARTTLS, or 465 with TLS">{(id, hint) =>
      <input id={id} aria-describedby={hint} inputMode="numeric" value={form.port} onChange={set('port')} />}</Field>
    <Field label="Security">{id =>
      <select id={id} value={form.security} onChange={set('security')}>
        <option value="starttls">STARTTLS</option><option value="tls">TLS</option></select>}</Field>
    <Field label="Sender address" hint="The address your emails come from">{(id, hint) =>
      <input id={id} aria-describedby={hint} type="email" value={form.sender} onChange={set('sender')} autoComplete="off" />}</Field>
    <Field label="Login (optional)" hint="Leave empty when it is the sender address">{(id, hint) =>
      <input id={id} aria-describedby={hint} value={form.username} onChange={set('username')} autoComplete="off" />}</Field>
    <Field label="Allowed recipients" hint="One per line: an address, or @yourcompany.com for every address there. The agent can email no one else.">{(id, hint) =>
      <textarea id={id} aria-describedby={hint} rows={3} value={form.recipients} onChange={set('recipients')} />}</Field>
  </fieldset>;
}

/** the database's address as the client types it (all text until saved). */
type AddressForm = { host: string; port: string; database: string; schema: string };

function addressForm(destination: DatabaseDestination | null, driver: 'postgresql' | 'mysql' | null): AddressForm {
  return destination ? { host: destination.host, port: String(destination.port), database: destination.database, schema: destination.schema }
    : { host: '', port: driver === 'mysql' ? '3306' : '5432', database: '', schema: driver === 'mysql' ? '' : 'public' };
}

function DatabaseAddressFields({ form, onChange, disabled }: { form: AddressForm; onChange: (form: AddressForm) => void; disabled: boolean }) {
  const t = useText();
  const set = (key: keyof AddressForm) => (event: { target: { value: string } }) => onChange({ ...form, [key]: event.target.value });
  const field = (key: keyof AddressForm, label: MessageKey, hint: MessageKey, numeric = false) =>
    <Field label={t(label)} hint={t(hint)}>{(id, described) =>
      <input id={id} aria-describedby={described} dir="ltr" value={form[key]} onChange={set(key)} autoComplete="off"
        {...(numeric ? { inputMode: 'numeric' as const } : {})} />}</Field>;
  return <fieldset className="credential-mail" disabled={disabled}>
    <legend>{t('credential.databaseAddress')}</legend>
    <p>{t('credential.databaseAddressNote')}</p>
    {field('host', 'credential.databaseHost', 'credential.databaseHostHint')}
    {field('port', 'credential.databasePort', 'credential.databasePortHint', true)}
    {field('database', 'credential.databaseName', 'credential.databaseNameHint')}
    {field('schema', 'credential.databaseSchema', 'credential.databaseSchemaHint')}
  </fieldset>;
}
