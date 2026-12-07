import { Link, Outlet, useLocation } from 'react-router-dom';
import { QueryClient, QueryClientProvider, useQueryClient } from '@tanstack/react-query';
import { useEffect, useState } from 'react';
import { getApiAuthRevision, savedTokenDroppedEvent } from './api/client';
import { useApiAuthRevision } from './hooks/useApiAuthRevision';
import { Button, Toast } from './components/ui/primitives';
import { UserMenu, type AuthStatus } from './components/ui/UserMenu';
import { Breadcrumb } from './components/ui/Breadcrumb';
import { ThemeToggle } from './components/ui/ThemeToggle';
import { CircleAlert, LayoutGrid } from 'lucide-react';
import { Logo } from '@agentogami/brand';
import { InboxLink } from './screens/Inbox';
import { OutOfCreditsDialog } from './components/OutOfCreditsDialog';
import { useReferralCapture } from './hooks/useBilling';
import { useScopeAttributes, useText, type MessageKey } from './i18n';
import { useAuth } from './hooks/useAuth';
import { MemberHome } from './screens/MemberHome';
import { JoinTeam } from './components/JoinTeam';

/** The two sign-in notices keep their English wording as the value; the words shown come from the message file. */
const authNotice: Record<AuthStatus, MessageKey> = { 'Sign-in token saved': 'shell.auth.saved', 'Signed out': 'shell.auth.signedOut', 'Sign-out failed': 'auth.signOutFailed', 'Token not saved': 'auth.tokenNotSaved', 'Token removed': 'auth.tokenDropped' };

/** the host sends a refused Google sign-in back to `/?signin_error=<code>`. The code is never shown: each has a plain message
 * (an unknown code gets the general one), and the parameter is removed from the address at once so a reload does not repeat it. */
const signInErrorText: Record<string, MessageKey> = {
  google_cancelled: 'auth.error.google_cancelled', google_flow: 'auth.error.google_flow', google_refused: 'auth.error.google_refused',
  google_unavailable: 'auth.error.google_unavailable', google_unverified: 'auth.error.google_unverified', not_invited: 'auth.error.not_invited',
  rate_limited: 'auth.error.rate_limited',
  //  (B9), owner 2026-11-04: open sign-up's own refusals, never the invite-list message.
  signup_removed: 'auth.error.signup_removed', signup_address: 'auth.error.signup_address', signup_closed: 'auth.error.signup_closed',
};
const SIGN_IN_ERROR = 'signin_error';
function useSignInError() {
  const [code, setCode] = useState<string | null>(() => new URLSearchParams(window.location.search).get(SIGN_IN_ERROR));
  useEffect(() => {
    const query = new URLSearchParams(window.location.search);
    if (!query.has(SIGN_IN_ERROR)) return;
    query.delete(SIGN_IN_ERROR);
    const rest = query.toString();
    window.history.replaceState(window.history.state, '', `${window.location.pathname}${rest ? `?${rest}` : ''}${window.location.hash}`);
  }, []);
  return { code, dismiss: () => setCode(null) };
}

/** 05.23 / shell foundation; screen and kernel migration are separate items. */
export default function App() {
  const authRevision = useApiAuthRevision();
  // Generic feedback survives session disposal; no principal or token data does.
  const [authStatus, setAuthStatus] = useState<AuthStatus | ''>('');
  const t = useText();
  const signInError = useSignInError();
  useEffect(() => {
    const show = () => setAuthStatus('Token removed');
    window.addEventListener(savedTokenDroppedEvent, show);
    return () => window.removeEventListener(savedTokenDroppedEvent, show);
  }, []);
  return <><AuthSession key={authRevision} authRevision={authRevision} onAuthStatus={setAuthStatus} signInError={signInError} />
    {authStatus && <Toast message={t(authNotice[authStatus])} onDismiss={() => setAuthStatus('')} />}</>;
}

type SignInError = { code: string | null; dismiss: () => void };
function AuthSession({ authRevision, onAuthStatus, signInError }: { authRevision: number; onAuthStatus: (status: AuthStatus) => void; signInError: SignInError }) {
  const inheritedClient = useQueryClient();
  const [queryClient] = useState(() => new QueryClient({ defaultOptions: inheritedClient.getDefaultOptions() }));
  useEffect(() => () => {
    // TanStack QueryClient.clear -> Query.destroy cancels the retryer. A late
    // transport response belongs only to this disposed client, never its successor.
    // StrictMode's same-session effect probe must not clear still-active observers.
    if (getApiAuthRevision() !== authRevision) queryClient.clear();
  }, [authRevision, queryClient]);
  return <QueryClientProvider client={queryClient}><AppShell authRevision={authRevision} onAuthStatus={onAuthStatus} signInError={signInError} /></QueryClientProvider>;
}

function AppShell({ authRevision, onAuthStatus, signInError }: { authRevision: number; onAuthStatus: (status: AuthStatus) => void; signInError: SignInError }) {
  const loc = useLocation();
  const t = useText();
  useReferralCapture(); //  (B7): `?ref=CODE` on any page; nothing happens while billing is off
  const scope = useScopeAttributes(); // the shell carries the person's language and direction; outside a provider it adds nothing
  // a team member sees the team's agents and their team chats only; every other page is the owner's (the host refuses it)
  const member = useAuth().member;
  const teamChat = /^\/workspaces\/[^/]+\/chat\/?$/.test(loc.pathname);
  useEffect(() => {
    // The previous task and its focused control were removed at the auth boundary.
    if (authRevision > 0) document.querySelector<HTMLButtonElement>('[aria-label="User menu"]')?.focus();
  }, [authRevision]);
  return <div className="app-shell" {...scope}>
    <a href="#main-content" className="shell-skip">{t('shell.skip')}</a>
    <header className="shell-topbar">
      <Link to="/" className="shell-brand" aria-label={t('shell.brand')}><Logo height={24} /><span className="shell-brand-product">{t('shell.brand.product')}</span></Link>
      {member && <span aria-hidden="true" className="shell-topbar-spacer" />}
      {!member && <nav aria-label="Main navigation" className="shell-desktop-nav">
        <Link className="shell-link" to="/" aria-current={loc.pathname === '/' ? 'page' : undefined}><LayoutGrid aria-hidden="true" />{t('shell.nav.agents')}</Link>
        <InboxLink />
      </nav>}
      <ThemeToggle />
      <UserMenu onAuthStatus={onAuthStatus} />
    </header>
    {signInError.code !== null && <div role="alert" className="shell-notice">
      <CircleAlert aria-hidden="true" strokeWidth={1.75} /><p>{t(signInErrorText[signInError.code] ?? 'auth.error.generic')}</p>
      <Button variant="quiet" onClick={signInError.dismiss}>{t('ui.dismiss')}</Button>
    </div>}
    {!member && <JoinTeam />}
    {!member && <Breadcrumb />}
    <div className="shell-body" data-seat-shell>
      <main id="main-content" tabIndex={-1} className="shell-main">{member && !teamChat ? <MemberHome /> : <Outlet />}</main>
    </div>
    {!member && <OutOfCreditsDialog />}
    {/* reference@bc909070 frontend/app/(app)/AppLayout.tsx:443: fixed mobile destinations. */}
    {!member && <nav aria-label="Phone navigation" className="shell-phone-nav">
      <Link className="shell-link" to="/" aria-current={loc.pathname === '/' ? 'page' : undefined}><LayoutGrid aria-hidden="true" />{t('shell.nav.agents')}</Link>
      <InboxLink />
    </nav>}
  </div>;
}
