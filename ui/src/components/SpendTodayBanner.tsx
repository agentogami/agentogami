import { TriangleAlert } from 'lucide-react';
import { Link } from 'react-router-dom';
import type { SpendToday } from '../api/overviewClient';
import { useLanguage, useText } from '../i18n';
import { percent } from './adminFormat';
import './SpendTodayBanner.css';

// The platform's daily limit, said to the operator before it blocks anyone (hosts/admin_overview.py, `now.spend_today`): a banner on the
// Overview and in the Inbox, and a small mark beside the Operator entries. Both show only from 80% of today's limit.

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
