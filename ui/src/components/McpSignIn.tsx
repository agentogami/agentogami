/** the card of a connected MCP server that asks for a sign-in. There is no value to enter and nothing to copy: the person signs in
 * on the server's own page, the platform keeps the grant in their credential custody, and this card only shows whether it is there. */
import { useEffect, useRef, useState } from 'react';
import { LogIn } from 'lucide-react';
import { mcpSignInStatus, startMcpSignIn } from '../api/credentialClient';
import type { McpSignInStatus } from '../api/credentialClient';
import { useApiAuthRevision } from '../hooks/useApiAuthRevision';
import { useText } from '../i18n';
import { Badge, Button, Card } from './ui/primitives';

const param = 'mcp_signin';
/** The page without the sign-in's answer, to come back to. */
function pageWithoutAnswer(): string {
  const url = new URL(window.location.href);
  url.searchParams.delete(param); url.searchParams.delete('server');
  return `${url.pathname}${url.search}`;
}

export function McpSignIn({ name }: { name: string }) {
  const revision = useApiAuthRevision();
  const t = useText();
  const alive = useRef(false);
  const [status, setStatus] = useState<McpSignInStatus | null>(null);
  const [failed, setFailed] = useState(false);
  const [busy, setBusy] = useState(false);
  const [message, setMessage] = useState('');

  useEffect(() => {
    alive.current = true;
    const controller = new AbortController();
    // The page the server sent the person back to carries the answer (`?mcp_signin=ok&server=<name>`): say it once, then drop it.
    const url = new URL(window.location.href);
    const answer = url.searchParams.get(param);
    if (answer && url.searchParams.get('server') === name) {
      setMessage(t(answer === 'ok' || answer === 'cancelled' || answer === 'flow' || answer === 'cimd_refused' ? `mcpSignIn.result.${answer}` as 'mcpSignIn.result.ok' : 'mcpSignIn.result.other'));
      window.history.replaceState(window.history.state, '', pageWithoutAnswer());
    }
    setStatus(null); setFailed(false);
    mcpSignInStatus(name, controller.signal).then(
      value => { if (alive.current && !controller.signal.aborted) setStatus(value); },
      () => { if (alive.current && !controller.signal.aborted) setFailed(true); });
    return () => { alive.current = false; controller.abort(); };
  }, [name, revision]);

  async function signIn() {
    if (busy) return;
    setBusy(true); setMessage('');
    const controller = new AbortController();
    try {
      const started = await startMcpSignIn(name, pageWithoutAnswer(), controller.signal);
      if ('url' in started) { window.location.assign(started.url); return; }
      if (alive.current) setMessage(started.message || t('mcpSignIn.result.other'));
    } catch {
      if (alive.current) setMessage(t('mcpSignIn.result.other'));
    }
    if (alive.current) setBusy(false);
  }

  const state = status?.state;
  const label = state === 'ready' ? t('mcpSignIn.ready') : state === 'needs_sign_in' ? t('mcpSignIn.again')
    : state === 'pending' ? t('mcpSignIn.pending') : t('mcpSignIn.signedOut');
  return <Card aria-label={t('mcpSignIn.title', { host: status?.host ?? name })} className="mcp-sign-in">
    <h2>{t('mcpSignIn.title', { host: status?.host ?? name })}</h2>
    <p>{t('mcpSignIn.intro')}</p>
    {!status && !failed && <p role="status">{t('mcpSignIn.loading')}</p>}
    {failed && <p role="alert">{t('mcpSignIn.error')}</p>}
    {status && <p role="status">
      <Badge tone={state === 'ready' ? 'success' : state === 'needs_sign_in' ? 'warning' : 'neutral'} mark={state === 'ready' || state === 'needs_sign_in'}>
        {state === 'needs_sign_in' ? t('mcpSignIn.signedOut') : label}</Badge>
      {state === 'needs_sign_in' && <> {label}</>}
    </p>}
    {status && !status.can_sign_in && <p role="alert">{t('mcpSignIn.noOrigin')}</p>}
    {message && <p role="status">{message}</p>}
    {status && status.can_sign_in && <Button variant="primary" onClick={() => void signIn()} disabled={busy} aria-busy={busy || undefined}>
      <LogIn aria-hidden="true" strokeWidth={1.75} size={16} /> {state === 'ready' || state === 'needs_sign_in' ? t('mcpSignIn.buttonAgain') : t('mcpSignIn.button')}</Button>}
  </Card>;
}
