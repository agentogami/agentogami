import { useQuery } from '@tanstack/react-query';
import { copyClient } from '../api/copyClient';
import { useApiAuthRevision } from '../hooks/useApiAuthRevision';
import { useText } from '../i18n';
import { Button, EmptyState, ErrorState, Loader } from '../components/ui/primitives';

/** Issue #111 / the read-only audit list of copies, for the deployment's operator. Ids and hashes only, never a document or an email. */
export function AdminCopies() {
  const t = useText();
  const revision = useApiAuthRevision();
  const copies = useQuery({ queryKey: ['admin-copies', revision], queryFn: ({ signal }) => copyClient.admin(signal), retry: false, refetchOnWindowFocus: false });
  if (copies.isLoading) return <Loader label={t('admin.copies.loading')} />;
  if (copies.isError || !copies.data) return <ErrorState title={t('admin.copies.errorTitle')} description={t('admin.copies.errorBody')}>
    <Button onClick={() => void copies.refetch()}>{t('admin.people.retry')}</Button></ErrorState>;
  if (copies.data.copies.length === 0) return <EmptyState title={t('admin.copies.empty')} />;
  return <table className="ui-table" aria-label={t('admin.copies.table')}><thead><tr>
    <th>{t('admin.copies.when')}</th><th>{t('admin.copies.source')}</th><th>{t('admin.copies.target')}</th><th>{t('admin.copies.state')}</th><th>{t('admin.copies.counts')}</th><th>{t('admin.copies.refusal')}</th></tr></thead>
    <tbody>{copies.data.copies.map(row => <tr key={row.copy_id}><td>{new Date(row.created_at).toLocaleString()}</td>
      <td className="mono">{row.source_workspace_id}</td><td className="mono">{row.target_workspace_id}</td><td>{row.state}</td>
      <td className="mono">{row.counts.documents ?? 0} / {row.counts.passages ?? 0}</td><td className="mono">{row.refusal_code ?? ''}</td></tr>)}</tbody></table>;
}
