import { TriangleAlert } from 'lucide-react';
import { Link } from 'react-router-dom';
import type { LiveCapacity, SpendToday } from '../api/overviewClient';
import { useLanguage, useText } from '../i18n';
import { count, percent } from './adminFormat';
import './SpendTodayBanner.css';

// The platform's daily limit, said to the operator before it blocks anyone (hosts/admin_overview.py, `now.spend_today`): a banner on the
// Overview and in the Inbox, and a small mark beside the Operator entries. Both show only from 80% of today's limit. The deployer's room
// for live agents (`now.live_capacity`) is said the same way, on the Overview and beside the same entries, from 80% of its slots.

/** The banner: warning from 80%, a stronger one once the limit is reached. It links to Spending limits, where the limit is raised. */
export function SpendBanner({ today }: { today: SpendToday }) {
  const t = useText();
  const { language } = useLanguage();
  if (today.state !== 'warning' && today.state !== 'reached') return null;
  const reached = today.state === 'reached';
  return <p className="spend-banner" data-state={today.state} role={reached ? 'alert' : 'status'}>
    <TriangleAlert aria-hidden="true" strokeWidth={1.75} />
    <span>{reached ? t('admin.ov.spendReached') : t('admin.ov.spendWarning', { percent: percent(language, (today.percent ?? 0) / 100) })}{' '}
      <Link to="/admin/budgets">{t('admin.ov.spendRaise')}</Link></span>
  </p>;
}

/** A small warning mark for a link: a name for a screen reader, the same figure in the tooltip. */
export function SpendMark({ today }: { today: SpendToday }) {
  const t = useText();
  if (today.state !== 'warning' && today.state !== 'reached') return null;
  const label = t(today.state === 'reached' ? 'admin.ov.markReached' : 'admin.ov.markWarning');
  return <span className="spend-mark" data-state={today.state} role="img" aria-label={label} title={label}><TriangleAlert aria-hidden="true" strokeWidth={2} /></span>;
}

/** The deployer's room: a warning from 80% of the live agents it can serve, a stronger one when every slot is taken. */
export function CapacityBanner({ capacity }: { capacity: LiveCapacity }) {
  const t = useText();
  const { language } = useLanguage();
  if (capacity.state !== 'warning' && capacity.state !== 'reached') return null;
  const reached = capacity.state === 'reached';
  const values = { live: count(language, capacity.live ?? 0), slots: count(language, capacity.slots ?? 0) };
  return <p className="spend-banner" data-state={capacity.state} role={reached ? 'alert' : 'status'}>
    <TriangleAlert aria-hidden="true" strokeWidth={1.75} />
    <span>{reached ? t('admin.ov.capacityReached', values)
      : t('admin.ov.capacityWarning', { ...values, percent: percent(language, (capacity.percent ?? 0) / 100) })}</span>
  </p>;
}

/** The mark for the deployer's room, beside the Operator links (the same look as the money's mark, its own name). */
export function CapacityMark({ capacity }: { capacity: LiveCapacity }) {
  const t = useText();
  if (capacity.state !== 'warning' && capacity.state !== 'reached') return null;
  const label = t(capacity.state === 'reached' ? 'admin.ov.capacityMarkReached' : 'admin.ov.capacityMarkWarning');
  return <span className="spend-mark" data-state={capacity.state} role="img" aria-label={label} title={label}><TriangleAlert aria-hidden="true" strokeWidth={2} /></span>;
}
