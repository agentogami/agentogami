/** 05.56: plain steps for the card's kind, click by click, from the host's one catalog (the helper's page reads the same words).
 * Closed until opened; fetched on first open; a failure is said in words and never blocks the card. */
import { useEffect, useRef, useState } from 'react';
import { databaseOf, type ConnectionNeed } from '../api/credentialClient';
import { loadGuide, type Guide } from '../api/credentialHelpClient';
import { useApiAuthRevision } from '../hooks/useApiAuthRevision';
import { useScopeAttributes, useText } from '../i18n';
import { Button } from './ui/primitives';
import './CredentialHelp.css';

export function CredentialGuide({ need }: { need: ConnectionNeed }) {
  const t = useText();
  const scope = useScopeAttributes();
  const revision = useApiAuthRevision();
  const [opened, setOpened] = useState(false);
  const [guide, setGuide] = useState<Guide | null>(null);
  const [failed, setFailed] = useState(false);
  const [copied, setCopied] = useState<number | null>(null);
  const key = JSON.stringify([revision, need.kind, need.service, databaseOf(need)?.database, databaseOf(need)?.schema, databaseOf(need)?.port]);
  const loaded = useRef('');
  useEffect(() => {
    if (!opened || loaded.current === key) return;
    loaded.current = key;
    const controller = new AbortController();
    setGuide(null); setFailed(false);
    loadGuide(need, controller.signal).then(found => { if (!controller.signal.aborted) setGuide(found); },
      () => { if (!controller.signal.aborted) setFailed(true); });
    return () => controller.abort();
  }, [opened, key]);
  async function copy(index: number, text: string) {
    try { await navigator.clipboard.writeText(text); setCopied(index); } catch { setCopied(null); }
  }
  return <details className="credential-guide" onToggle={event => setOpened((event.target as HTMLDetailsElement).open)} {...scope}>
    <summary>{t('guide.title')}</summary>
    {opened && !guide && !failed && <p role="status">{t('guide.loading')}</p>}
    {failed && <p role="alert">{t('guide.unavailable')}</p>}
    {guide && <><h3>{guide.title}</h3>
      {guide.egress_ip && <p>{t('guide.egress', { ip: guide.egress_ip })}</p>}
      <ol dir="ltr" lang="en">{guide.steps.map((step, index) => <li key={index}>{step.text}
        {step.statement && <div className="credential-statement">
          <pre aria-label={t('guide.statement')}>{step.statement}</pre>
          <Button variant="quiet" onClick={() => void copy(index, step.statement!)}>{copied === index ? t('guide.copied') : t('guide.copy')}</Button>
        </div>}</li>)}</ol></>}
  </details>;
}
