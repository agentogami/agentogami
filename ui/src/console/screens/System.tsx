import { useEffect, useState } from 'react';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { CircleAlert, CircleCheck, Database, Download, HardDrive, LoaderCircle, RotateCcw, ScrollText, Server } from 'lucide-react';
import { useText } from '../../i18n';
import { Button, ConfirmDialog, ErrorState, IconTile, Toast } from '../../components/ui/primitives';
import { ApiError, consoleApi, type BackupFile, type SystemState } from '../api';
import { Meter } from '../charts';
import { Fact, Nothing, PageHeader, Panel, Skeleton, useFormat } from '../parts';

export function SystemScreen() {
  const t = useText();
  const f = useFormat();
  const queries = useQueryClient();
  const [toast, setToast] = useState('');
  // A restore stops the agent: the supervisor puts the backup back before it serves again (appliance_backup.py). While
  // that happens this page keeps asking, and `last_restore` changing is how it learns the answer — no clock of ours.
  const [asked, setAsked] = useState<{ name: string; was: string | null } | null>(null);
  const system = useQuery({
    queryKey: ['system'], queryFn: consoleApi.system,
    // While a restore is waiting this page asks every two seconds, and keeps asking through the restart it causes:
    // the container is down for as long as `pg_restore` takes, so a failed read is expected, not an error.
    refetchInterval: query => (asked !== null || query.state.data?.restore_asked ? 2_000 : 30_000),
    retry: count => count < (asked !== null ? 60 : 1),
  });
  const data = system.data;
  const waiting = asked !== null || !!data?.restore_asked;
  useEffect(() => {
    // Answered only when the request is gone and the outcome is a new one: an outcome that is still the old one, or
    // missing, means this restore has not been written yet (`_done` writes it before it removes the request), and a
    // reload always shows the server's own state instead of this page's wait.
    if (!asked || !data || data.restore_asked || !data.last_restore || data.last_restore.at === asked.was) return;
    setAsked(null);
    setToast(t(data.last_restore.ok ? 'owner.system.restored' : 'owner.system.restoreFailed'));
    void queries.invalidateQueries();   // the agent's whole history may be another one now
  }, [asked, data, queries, t]);
  const lagging = !!data && data.outbox.unexported > 0 && (data.outbox.oldest_age_s ?? 0) > 60;
  return <>
    <PageHeader title={t('owner.nav.system')} subtitle={t('owner.system.subtitle')} />
    {system.isError && !waiting && <ErrorState title={t('owner.error.title')} description={t('owner.error.body')} />}
    {system.isPending && <Skeleton rows={4} />}
    {data && <div className="oc-stack">
      {waiting && <p role="status" className="oc-banner"><LoaderCircle className="oc-spin" aria-hidden="true" strokeWidth={1.75} />
        {t('owner.system.restoring', { taken: backupTime(stampOf(asked?.name ?? data.restore_asked?.backup ?? ''), f.language) })}</p>}
      <Panel className={data.serving && !lagging ? 'oc-health is-ok' : 'oc-health'} label={t('owner.system.health')}>
        <div className="oc-health-head">{data.serving && !lagging ? <CircleCheck aria-hidden="true" strokeWidth={1.75} /> : <CircleAlert aria-hidden="true" strokeWidth={1.75} />}
          <div><h2>{data.serving && !lagging ? t('owner.system.allGood') : t('owner.system.notAll')}</h2>
            <p className="oc-note">{t('owner.system.healthNote')}</p></div></div>
        <ul className="oc-health-list">
          <li><Server aria-hidden="true" strokeWidth={1.75} /><span>{t('owner.system.agent')}</span>
            <span className={data.serving ? 'oc-tone-success' : 'oc-tone-danger'}>{data.serving ? t('owner.system.serving') : t('owner.system.stopped')}</span></li>
          <li><Database aria-hidden="true" strokeWidth={1.75} /><span>{t('owner.system.database')}</span>
            <span className="oc-tone-success">{t('owner.system.answering')}</span></li>
          <li><ScrollText aria-hidden="true" strokeWidth={1.75} /><span>{t('owner.system.records')}</span>
            <span className={lagging ? 'oc-tone-warning' : 'oc-tone-success'}>{data.outbox.unexported === 0 ? t('owner.system.upToDate')
              : t('owner.system.behind', { count: f.number(data.outbox.unexported), seconds: f.number(Math.round(data.outbox.oldest_age_s ?? 0)) })}</span></li>
        </ul>
      </Panel>
      <div className="oc-two">
        <Panel title={t('owner.system.versions')}>
          <div className="oc-facts oc-facts--flush">
            <Fact label={t('owner.system.agentName')} value={<span dir="auto">{data.agent.title ?? data.agent.name ?? '—'}</span>} />
            {data.spec_hash && <Fact label={t('owner.system.definition')} value={<span className="oc-mono">{data.spec_hash.slice(0, 12)}</span>} />}
            <Fact label={data.product} value={<span className="oc-mono">{data.version}</span>} />
            <Fact label={t('owner.system.schema')} value={<span className="oc-mono">{data.database.revision ?? '—'}</span>} />
            <Fact label={t('owner.system.started')} value={f.when(data.started_at)} />
          </div>
          <p className="oc-note">{t('owner.system.updates')}</p>
        </Panel>
        <Panel title={t('owner.system.storage')}>
          <div className="oc-storage"><IconTile icon={HardDrive} />
            <div><p className="oc-tests-line">{t('owner.system.database')}: {f.bytes(data.database.bytes)}</p>
              {data.volume && <p className="oc-note">{t('owner.system.free', { free: f.bytes(data.volume.free), total: f.bytes(data.volume.total) })}</p>}</div></div>
          {data.volume && <Meter value={data.volume.used} max={data.volume.total} tone={data.volume.free / data.volume.total < 0.1 ? 'danger' : 'primary'}
            label={t('owner.system.used', { share: f.percent(data.volume.used / data.volume.total) })} />}
        </Panel>
      </div>
      <Backups data={data} waiting={waiting} onAsked={name => setAsked({ name, was: data.last_restore?.at ?? null })} onToast={setToast} />
      <Panel title={t('owner.system.logs')}><p className="oc-text">{t('owner.system.logsBody')}</p>
        <pre className="oc-code-block" dir="ltr"><code>docker logs --tail 200 &lt;container&gt;</code></pre></Panel>
    </div>}
    {toast && <Toast message={toast} onDismiss={() => setToast('')} />}
  </>;
}

/** The volume's backups: the owner's own, and the one the supervisor takes before an upgrade changes the database. The
 * owner takes one now, keeps the file, or has one put back (step 8; `appliance_backup.py`). */
function Backups({ data, waiting, onAsked, onToast }: {
  data: SystemState; waiting: boolean; onAsked: (name: string) => void; onToast: (message: string) => void;
}) {
  const t = useText();
  const f = useFormat();
  const queries = useQueryClient();
  const [ask, setAsk] = useState<BackupFile | null>(null);
  const [problem, setProblem] = useState('');
  const make = useMutation({
    mutationFn: consoleApi.backup,
    onMutate: () => setProblem(''),
    onSuccess: made => { onToast(t('owner.system.backupMade', { size: f.bytes(made.bytes) })); void queries.invalidateQueries({ queryKey: ['system'] }); },
    onError: error => setProblem(t(error instanceof ApiError && error.status === 409 ? 'owner.system.backupBusy'
      : error instanceof ApiError && error.status === 507 ? 'owner.system.backupNoRoom' : 'owner.system.backupFailed')),
  });
  const busy = make.isPending || data.backing_up;
  const rows = [...data.backups].sort((a, b) => b.taken_at.localeCompare(a.taken_at));
  return <Panel title={t('owner.system.backups')} aside={data.volume && <Button variant="primary" disabled={busy || waiting}
    aria-busy={busy || undefined} onClick={() => make.mutate()}>{busy ? t('owner.system.backingUp') : t('owner.system.backupNow')}</Button>}>
    <p className="oc-text">{t('owner.system.backupsNote')}</p>
    {!data.volume && <Nothing>{t('owner.system.noVolume')}</Nothing>}
    {problem && <p role="alert" className="oc-form-error">{problem}</p>}
    {data.volume && (rows.length === 0 ? <Nothing>{t('owner.system.noBackups')}</Nothing> : <div className="oc-table-wrap"><table className="oc-table">
      <thead><tr><th scope="col">{t('owner.system.taken')}</th><th scope="col">{t('owner.system.why')}</th>
        <th scope="col" className="oc-end">{t('owner.system.size')}</th>
        <th scope="col" className="oc-end"><span className="oc-visually-hidden">{t('owner.system.keeping')}</span></th></tr></thead>
      <tbody>{rows.map(backup => <tr key={backup.name}><td className="oc-num">{backupTime(backup.taken_at, f.language)}</td>
        <td>{backup.kind === 'owner' ? t('owner.system.byYou')
          : t('owner.system.beforeUpgrade', { from: backup.from_revision ?? '—', to: backup.to_revision ?? '—' })}</td>
        <td className="oc-end oc-num">{f.bytes(backup.bytes)}</td>
        <td className="oc-end"><span className="oc-row-actions oc-row-actions--end">
          <a className="ui-button ui-button--quiet oc-download" href={consoleApi.backupFile(backup.name)} download={backup.name}>
            <Download aria-hidden="true" strokeWidth={1.75} />{t('owner.system.keep')}</a>
          <Button variant="quiet" disabled={waiting || busy} onClick={() => setAsk(backup)}>
            <RotateCcw aria-hidden="true" strokeWidth={1.75} />{t('owner.system.putBack')}</Button></span></td></tr>)}</tbody>
    </table></div>)}
    {data.last_restore && <p className={data.last_restore.ok ? 'oc-note' : 'oc-note oc-tone-warning'}>
      {t(data.last_restore.ok ? 'owner.system.lastRestore' : 'owner.system.lastRestoreFailed',
        { taken: backupTime(stampOf(data.last_restore.backup), f.language), when: f.when(data.last_restore.at) })}</p>}
    <ConfirmDialog open={ask !== null} title={t('owner.system.putBackTitle')} confirmLabel={t('owner.system.putBackConfirm')}
      confirmVariant="danger" description={ask ? t('owner.system.putBackBody', { taken: backupTime(ask.taken_at, f.language) }) : ''}
      onClose={() => setAsk(null)} onConfirm={async () => {
        const name = ask?.name;
        if (!name) return;
        try { await consoleApi.restore(name); }
        catch (error) {
          throw new Error(t(error instanceof ApiError && error.status === 409
            ? 'owner.system.putBackGone' : 'owner.system.putBackRefused'));
        }
        onAsked(name);
      }} />
  </Panel>;
}

/** The stamp a backup's name starts with (both kinds carry it: `appliance_backup.py`). */
function stampOf(name: string): string {
  return name.split('-', 1)[0] ?? '';
}

function backupTime(stamp: string, language: string): string {
  const match = /^(\d{4})(\d{2})(\d{2})T(\d{2})(\d{2})(\d{2})Z$/.exec(stamp);
  if (!match) return stamp;
  const [, y, m, d, h, min, s] = match.map(Number);
  return new Date(Date.UTC(y, m - 1, d, h, min, s)).toLocaleString(language, { dateStyle: 'medium', timeStyle: 'short' });
}
