import { Link } from 'react-router-dom';
import { Coins } from 'lucide-react';
import { useBillingStatus } from '../hooks/useBilling';
import { whole } from './billingFormat';
import { useLanguage, useText } from '../i18n';
import '../screens/Billing.css';

/**  / spec B7: the credits that are left, near the brief box. Nothing is drawn while billing is off, the person is signed out, or the
 * balance is not known yet. Under a tenth of the monthly allowance it turns to a warning; at zero it says so. */
export function CreditsChip() {
  const t = useText();
  const { language } = useLanguage();
  const status = useBillingStatus({ refreshMs: 60_000 });
  const data = status.data;
  if (!data) return null;
  const out = data.available <= 0;
  const low = !out && data.allowance.total > 0 && data.available < data.allowance.total / 10 && data.credits === 0;
  return <Link className="credits-chip" to="/settings/billing" data-out={out || undefined} data-low={low || undefined}>
    <Coins aria-hidden="true" strokeWidth={1.75} />{out ? t('billing.chip.out') : t('billing.chip.left', { n: whole(language, data.available), unit: data.unit })}</Link>;
}
