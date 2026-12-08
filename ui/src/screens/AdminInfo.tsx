import { useQuery } from '@tanstack/react-query';
import { adminModelsClient, adminSystemClient } from '../api/operatorClient';
import { useApiAuthRevision } from '../hooks/useApiAuthRevision';
import { useLanguage, useText } from '../i18n';
import { count, usd } from '../components/adminFormat';
import { Badge, Button, EmptyState, ErrorState, Loader } from '../components/ui/primitives';
import './AdminInfo.css';

//  (4) and (5): two read-only views. Models: the deployment file's roles with their prices (a change needs a deploy, so nothing
// here is editable). System: version, health and which optional features are configured, as On or Off, never a value.
// A role's fallback chain follows its row, each model labelled with its place in the chain.

export function AdminModels() {
  const revision = useApiAuthRevision();
  const t = useText();
  const { language } = useLanguage();
  const models = useQuery({ queryKey: ['admin-models', revision], queryFn: ({ signal }) => adminModelsClient.read(signal), retry: false, refetchOnWindowFocus: false });
  if (models.isLoading) return <Loader label={t('admin.models.loading')} />;
  if (models.isError || !models.data) return <ErrorState title={t('admin.models.errorTitle')} description={t('admin.models.errorBody')}>
    <Button onClick={() => void models.refetch()}>{t('admin.people.retry')}</Button></ErrorState>;
  const dash = (value: number | null, show: (value: number) => string) => value === null
    ? <span aria-label={t('admin.na')}>—</span> : <span className="nums">{show(value)}</span>;
  const price = (value: number | null) => dash(value, number => usd(language, number));
  const size = (value: number | null) => dash(value, number => count(language, number));
  return <>
    <p className="ui-secondary">{t('admin.models.note')} {t('admin.models.units')}</p>
    {models.data.models.length === 0 ? <EmptyState title={t('admin.models.none')} /> : <div className="ui-table-wrap">
      <table className="ui-table admin-models" aria-label={t('admin.models.table')}>
        <thead><tr>{(['role', 'model', 'input', 'output', 'cacheRead', 'cacheWrite', 'window', 'maxOutput'] as const).map(column =>
          <th scope="col" key={column} className={column === 'role' || column === 'model' ? undefined : 'admin-num'}>{t(`admin.models.col.${column}`)}</th>)}</tr></thead>
        <tbody>{models.data.models.map(row => <tr key={`${row.role}:${row.fallback ?? 0}:${row.provider}:${row.model}`}>
          <th scope="row" data-label={t('admin.models.col.role')}>{row.role}{row.fallback
            ? <span className="admin-fallback">{t('admin.models.fallback', { n: count(language, row.fallback) })}</span> : null}</th>
          <td data-label={t('admin.models.col.model')}><span dir="ltr" className="admin-model">{row.model}</span><span dir="ltr" className="admin-provider">{row.provider}</span></td>
          <td className="admin-num" data-label={t('admin.models.col.input')}>{price(row.input_usd_per_mtok)}</td>
          <td className="admin-num" data-label={t('admin.models.col.output')}>{price(row.output_usd_per_mtok)}</td>
          <td className="admin-num" data-label={t('admin.models.col.cacheRead')}>{price(row.cache_read_usd_per_mtok)}</td>
          <td className="admin-num" data-label={t('admin.models.col.cacheWrite')}>{price(row.cache_write_usd_per_mtok)}</td>
          <td className="admin-num" data-label={t('admin.models.col.window')}>{size(row.window)}</td>
          <td className="admin-num" data-label={t('admin.models.col.maxOutput')}>{size(row.max_output)}</td>
        </tr>)}</tbody></table></div>}
  </>;
}

export function SystemCard() {
  const revision = useApiAuthRevision();
  const t = useText();
  const system = useQuery({ queryKey: ['admin-system', revision], queryFn: ({ signal }) => adminSystemClient.read(signal), retry: false, refetchOnWindowFocus: false });
  if (system.isLoading) return <Loader label={t('admin.system.loading')} />;
  if (system.isError || !system.data) return <section className="admin-system" aria-label={t('admin.system.title')}>
    <h2>{t('admin.system.title')}</h2><p role="alert">{t('admin.system.errorTitle')}</p>
    <div><Button onClick={() => void system.refetch()}>{t('admin.system.retry')}</Button></div></section>;
  const data = system.data;
  const onOff = (on: boolean) => <Badge>{t(on ? 'admin.system.on' : 'admin.system.off')}</Badge>;
  return <section className="admin-system" aria-label={t('admin.system.title')}>
    <h2>{t('admin.system.title')}</h2>
    <dl>
      <div><dt>{t('admin.system.version')}</dt><dd dir="ltr" className="admin-mono">{data.version}</dd></div>
      <div><dt>{t('admin.system.contracts')}</dt><dd dir="ltr" className="admin-mono">{data.contracts_version}</dd></div>
      <div><dt>{t('admin.system.health')}</dt><dd><Badge tone={data.healthy ? 'success' : 'danger'} mark>{t(data.healthy ? 'admin.system.healthy' : 'admin.system.unhealthy')}</Badge></dd></div>
      <div><dt>{t('admin.system.google')}</dt><dd>{onOff(data.google_signin)}</dd></div>
      <div><dt>{t('admin.system.web')}</dt><dd>{onOff(data.web_search)}</dd></div>
      <div><dt>{t('admin.system.embeddings')}</dt><dd>{onOff(data.knowledge_embeddings)}</dd></div>
    </dl></section>;
}
