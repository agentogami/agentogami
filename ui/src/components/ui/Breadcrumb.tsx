import { Link, useLocation } from 'react-router-dom';
import { useText } from '../../i18n';
export function Breadcrumb() {
  const { pathname } = useLocation();
  const t = useText();
  if (pathname === '/' || pathname === '/agents' || pathname === '/usage') return null;   // top-level rail destinations
  if (/^\/workspaces\/[^/]+\/agent\//.test(pathname) || pathname.startsWith('/dev/')) return null;
  if (/^\/workspaces\/[^/]+\/chat$/.test(pathname)) return null;   // the team chat has its own way back to the agent   // the hidden design kit page has no trail
  const current = /^\/admin(?:\/|$)/i.test(pathname) ? t('shell.operator')
    : pathname === '/connect' ? t('connect.page.title')
    : pathname === '/pricing' ? t('billing.crumb.pricing') : pathname === '/settings/billing' || pathname === '/billing/success' ? t('billing.crumb.billing')
    : pathname === '/affiliate' ? t('billing.crumb.affiliate') : pathname === '/settings/team' ? t('team.title') : pathname === '/settings/models' ? t('models.title')
    : pathname === '/inbox' ? t('shell.nav.inbox') : pathname.includes('/studio') ? t('shell.crumb.design')
    : pathname.includes('/operate') ? t('shell.crumb.manage') : t('shell.crumb.runs');
  return <nav aria-label="Breadcrumb" className="shell-breadcrumb shell-breadcrumb--page"><ol>
    <li><Link to="/">{t('shell.nav.agents')}</Link></li>
    <li><span aria-current="page">{current}</span></li>
  </ol></nav>;
}
