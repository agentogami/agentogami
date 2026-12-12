import { useQuery } from '@tanstack/react-query';
import { Link } from 'react-router-dom';
import { requestJson } from '../api/client';
import { useOperatorAccess } from '../api/operatorClient';
import { useApiAuthRevision } from '../hooks/useApiAuthRevision';
import { useText } from '../i18n';

// The first run of a self-hosted install (the Models and keys page): while the brain's own model has no usable key, the operator, and
// nobody else, sees one line on Home pointing to where a key is set. It blocks nothing. The count is the admin System read's
// `keys_missing` (hosts/admin_system.py), the same query the System card makes.
export function OperatorKeysNotice() {
  const revision = useApiAuthRevision();
  const t = useText();
  const operator = useOperatorAccess();
  const system = useQuery({ queryKey: ['admin-system', revision], enabled: Boolean(operator.data),
    queryFn: ({ signal }) => requestJson<{ keys_missing?: number | null }>('/api/admin/system', { signal }), retry: false,
    refetchOnWindowFocus: false });
  if (!operator.data || !system.data?.keys_missing) return null;
  return <p className="home-waiting" role="status">
    <span className="home-waiting-dot" aria-hidden="true" />
    <span>{t('admin.keys.homeMissing')}</span>
    <Link to="/admin/models">{t('admin.keys.homeOpen')}</Link>
  </p>;
}
