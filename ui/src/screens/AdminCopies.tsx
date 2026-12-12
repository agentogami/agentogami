import { useQuery } from '@tanstack/react-query';
import { copyClient } from '../api/copyClient';
import { useApiAuthRevision } from '../hooks/useApiAuthRevision';
import { useLanguage, useText } from '../i18n';
import { utcTime } from '../components/adminFormat';
import './AdminInfo.css';
import { Button, EmptyState, ErrorState, Loader } from '../components/ui/primitives';

/** Issue #111 / the read-only audit list of copies, for the deployment's operator. Ids and hashes only, never a document or an email. */
export function AdminCopies() {
  const t = useText();
  const { language } = useLanguage();
  const revision = useApiAuthRevision();
  const copies = useQuery({ queryKey: ['admin-copies', revision], queryFn: ({ signal }) => copyClient.admin(signal), retry: false, refetchOnWindowFocus: false });
  if (copies.isLoading) return <Loader label={t('admin.copies.loading')} />;
  if (copies.isError || !copies.data) return <ErrorState title={t('admin.copies.errorTitle')} description={t('admin.copies.errorBody')}>
    <Button onClick={() => void copies.refetch()}>{t('admin.people.retry')}</Button></ErrorState>;
  if (copies.data.copies.length === 0) return <EmptyState title={t('admin.copies.empty')} />;
  const label = (key: 'when' | 'source' | 'target' | 'state' | 'counts' | 'refusal') => t(`admin.copies.${key}`);
  return <div className="ui-table-wrap"><table className="ui-table admin-copies" aria-label={t('admin.copies.table')}><thead><tr>
    <th scope="col">{label('when')}</th><th scope="col">{label('source')}</th><th scope="col">{label('target')}</th><th scope="col">{label('state')}</th><th scope="col">{label('counts')}</th><th scope="col">{label('refusal')}</th></tr></thead>
    <tbody>{copies.data.copies.map(row => <tr key={row.copy_id}><td data-label={label('when')}>{utcTime(language, row.created_at)}</td>
      <td data-label={label('source')} className="mono">{row.source_workspace_id}</td><td data-label={label('target')} className="mono">{row.target_workspace_id}</td>
      <td data-label={label('state')}>{row.state}</td>
      <td data-label={label('counts')} className="mono">{row.counts.documents ?? 0} / {row.counts.passages ?? 0}</td><td data-label={label('refusal')} className="mono">{row.refusal_code ?? ''}</td></tr>)}</tbody></table></div>;
}
