import { Link } from 'react-router-dom';
import { WalletCards } from 'lucide-react';
import { useAuth } from '../hooks/useAuth';
import { useText } from '../i18n';
import { isolate } from './hostPhrases';
import { EmptyState } from './ui/primitives';

/** What a team builder sees on a page of the account owner's billing (plans, checkout, credits): one plain sentence that the owner
 * manages it, by their address when the session knows it, and the way Home. Nothing is asked of the host and nobody may do more than
 * before (the host refuses the owner's billing routes to a builder, 403 `owner_only`). A build whose extension adds billing pages
 * renders this for a builder in place of a silent redirect: `auth.role === 'builder' ? <OwnerManagesBilling /> : <Page />`. */
export function OwnerManagesBilling() {
  const t = useText();
  const owner = useAuth().teamOwnerEmail;
  return <div className="owner-manages-billing">
    <EmptyState icon={WalletCards} title={t('team.billing.ownerTitle')}
      description={owner ? t('team.billing.ownerNamed', { email: isolate(owner) }) : t('team.billing.owner')}>
      <Link className="ui-button ui-button--secondary" to="/">{t('notFound.home')}</Link>
    </EmptyState>
  </div>;
}
