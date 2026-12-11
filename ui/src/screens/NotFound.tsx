import { Compass } from 'lucide-react';
import { Link } from 'react-router-dom';
import { useAuth } from '../hooks/useAuth';
import { useText } from '../i18n';
import { EmptyState } from '../components/ui/primitives';

/** An address Studio has no page for (a mistyped or old link). A calm page inside the shell, not the crash screen (that one stays for
 * real crashes, components/ErrorScreen.tsx). Signed in, the way back is the agents list; signed out it is the home page. */
export function NotFound() {
  const t = useText();
  const { signedIn } = useAuth();
  return <div className="not-found">
    <EmptyState icon={Compass} title={t('notFound.title')} description={t('notFound.text')}>
      <Link className="ui-button ui-button--primary" to={signedIn ? '/agents' : '/'}>{t(signedIn ? 'notFound.agents' : 'notFound.home')}</Link>
    </EmptyState>
  </div>;
}
