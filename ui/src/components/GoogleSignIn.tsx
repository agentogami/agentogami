import { LogIn } from 'lucide-react';
import { googleSignInUrl } from '../api/client';
import { useText } from '../i18n';
import { Button } from './ui/primitives';

/** where the host sends the person after Google: this same page, minus a sign-in error left by an earlier try. */
export function googleReturnPath(location: Pick<Location, 'pathname' | 'search'> = window.location): string {
  const query = new URLSearchParams(location.search);
  query.delete('signin_error');
  const rest = query.toString();
  return `${location.pathname}${rest ? `?${rest}` : ''}`;
}

/** what signing in agrees to (the terms say "by signing in"), where a person first signs in. The pages live on the public site. */
export function SignInTerms() {
  const t = useText();
  const link = (path: string, words: string) => <a href={`https://agentogami.com/legal/${path}`} target="_blank" rel="noopener noreferrer">{words}</a>;
  return <p className="auth-terms" data-testid="sign-in-terms">
    {t('auth.terms.before')} {link('terms', t('auth.terms.terms'))} {t('auth.terms.and')} {link('privacy', t('auth.terms.privacy'))}{t('auth.terms.after')}
  </p>;
}

/** "Continue with Google": the primary way in when the host offers it. A full-page navigation, because the host answers with a
 * redirect to Google. Text only (no Google logo image). */
export function GoogleSignInButton({ autoFocus = false }: { autoFocus?: boolean }) {
  const t = useText();
  return <Button variant="primary" data-dialog-autofocus={autoFocus ? '' : undefined}
    onClick={() => window.location.assign(googleSignInUrl(googleReturnPath()))}><LogIn strokeWidth={1.75} aria-hidden="true" />{t('auth.google')}</Button>;
}
