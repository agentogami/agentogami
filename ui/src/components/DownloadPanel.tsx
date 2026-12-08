import { useState } from 'react';
import { useQueryClient } from '@tanstack/react-query';
import { Container, Download, Loader2 } from 'lucide-react';
import { ApiFixError } from '../api/client';
import { buildDownload, takeDownload, type DownloadView } from '../api/downloadClient';
import { useDownloadView } from '../hooks/useDownloadView';
import { useApiAuthRevision } from '../hooks/useApiAuthRevision';
import { useLanguage, useText } from '../i18n';
import { Badge, Button } from './ui/primitives';
import './LivePanel.css';

/** Docker feature step 7: "Run it yourself". The client takes their agent away as one Docker image,
 * built on this server from the version they approved and proved there before the file was written. The page asks,
 * waits and hands the file over; it never builds, and it shows only what the builder read back. Slice 11: where the server does
 * not offer it, the block says so in plain words; the container never connects back, so the loop is the file and the import card. */
export function DownloadPanel({ workspaceId }: { workspaceId: string }) {
  const t = useText();
  const { language } = useLanguage();
  const revision = useApiAuthRevision();
  const cache = useQueryClient();
  const [busy, setBusy] = useState('');
  const [error, setError] = useState('');
  const query = useDownloadView(workspaceId);
  const view = query.data;
  if (query.isError) return <section className="live-panel live-channels" aria-label={t('download.title')}>
    <h3>{t('download.title')}</h3><p role="alert">{t('download.unreadable')}</p>
    <div className="spec-review-actions"><Button onClick={() => void query.refetch()}>{t('agent.where.retry')}</Button></div>
  </section>;
  if (!view) return null;
  // Slice 11: a server that does not offer the download (the server's own switch, which this page never changes) says so in plain words
  // instead of showing nothing: no button, nothing to ask for, and the import card stays hidden.
  if (!view.configured) return <section className="live-panel live-channels" aria-label={t('download.title')}>
    <h3>{t('download.title')}</h3>
    <p className="live-channels-intro">{t('download.intro')}</p>
    <p role="status"><Badge>{t('download.status.off')}</Badge> {t('download.offHere')}</p>
  </section>;

  async function act(name: string, action: () => Promise<DownloadView | void>) {
    setBusy(name); setError('');
    try {
      const next = await action();
      if (next) cache.setQueryData(['download', revision, workspaceId], next);
    } catch (reason) {
      setError(reason instanceof ApiFixError && reason.message ? reason.message : t('download.error'));
      void cache.invalidateQueries({ queryKey: ['download', revision, workspaceId] });
    } finally { setBusy(''); }
  }

  const size = view.bytes === null ? 0 : Math.max(1, Math.round(view.bytes / 1_000_000));
  return <section className="live-panel live-channels" aria-label={t('download.title')} aria-busy={busy !== '' || view.status === 'building'}>
    <h3>{t('download.title')}</h3>
    <p className="live-channels-intro">{t('download.intro')}</p>
    <div className="live-channel-grid">
      <article className="live-channel" aria-label={t('download.docker')}>
        <h4><Container aria-hidden="true" strokeWidth={1.75} />{t('download.docker')}</h4>
        {!view.builder_running && view.status !== 'ready' && view.status !== 'building'
          && <p role="status"><Badge>{t('download.status.off')}</Badge> {t('download.noBuilder')}</p>}
        {view.status === 'building' && <p role="status"><Badge tone="neutral">{t('download.status.building')}</Badge>
          {view.builder_running ? <> {t('download.takesMinutes')}</> : <> {t('download.stoppedBuilding')}</>}
          {view.step ? <> · <span dir="auto" className="bidi-auto">{view.step}</span></> : null}</p>}
        {view.status === 'failed' && <>
          <p role="status"><Badge mark tone="danger">{t('download.status.failed')}</Badge></p>
          {view.reason && <p role="alert" dir="auto" className="bidi-auto">{view.reason}</p>}</>}
        {view.status === 'ready' && <>
          <p role="status"><Badge mark tone="success">{t('download.status.ready')}</Badge>
            {view.built_at ? <> · {t('download.builtAt', { when: new Date(view.built_at).toLocaleDateString(language === 'en' ? undefined : language) })}</> : null}</p>
          <p>{t('download.file', { name: view.name ?? '', size })}</p>
          <p className="live-advanced-note">{t('download.checksum')} <code dir="ltr">{(view.sha256 ?? '').slice(0, 16)}…</code></p>
          <p>{t('download.what')}</p></>}
        {view.status === 'none' && <p>{view.reason ?? t('download.notYet')}</p>}
        <div className="spec-review-actions">
          {view.status === 'ready' && <Button variant="primary" disabled={busy !== ''}
            onClick={() => void act('file', () => takeDownload(workspaceId, view.name ?? 'agent.tar.gz'))}>
            <Download aria-hidden="true" strokeWidth={1.75} />{busy === 'file' ? t('download.preparing') : t('download.take')}</Button>}
          {view.can_build && <Button variant={view.status === 'failed' ? 'secondary' : 'primary'} disabled={busy !== ''}
            onClick={() => void act('build', () => buildDownload(workspaceId))}>
            {view.status === 'failed' ? t('download.again') : t('download.build')}</Button>}
          {view.status === 'building' && <span className="live-advanced-note"><Loader2 aria-hidden="true" strokeWidth={1.75} /></span>}
        </div>
        {error && <p role="alert" dir="auto" className="bidi-auto">{error}</p>}
      </article>
    </div>
  </section>;
}
