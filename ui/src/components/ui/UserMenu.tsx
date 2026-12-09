import { useEffect, useRef, useState } from 'react';
import { Link } from 'react-router-dom';
import { signInWithToken, signOut } from '../../api/client';
import { useAuth } from '../../hooks/useAuth';
import { Button, Dialog } from './primitives';
import { useOperatorAccess } from '../../api/operatorClient';
import { useBillingOn } from '../../hooks/useBilling';
import { LanguageSetting, useText } from '../../i18n';
import { useViewMode, type ViewMode } from '../../store/viewMode';
import { openSignInEvent, type OpenSignInDetail } from '../SignInNeeded';
import { GoogleSignInButton, SignInTerms } from '../GoogleSignIn';
import { Logo, useRevealOnce } from '@agentogami/brand';

/** brand.md 15.2: the sign-in dialog is Studio's sign-in screen; the logo's reveal plays there once per visit. Mounted only while the
 * dialog is open, so the reveal is not spent on page load. */
function SignInLogo() {
  return <div className="sign-in-logo"><Logo height={40} state={useRevealOnce('login')} /></div>;
}
export type AuthStatus = 'Sign-in token saved' | 'Signed out' | 'Sign-out failed' | 'Token not saved' | 'Token removed';
export function UserMenu({ onAuthStatus }: { onAuthStatus: (status: AuthStatus) => void }) {
  const operator = useOperatorAccess();
  const billing = useBillingOn();   //  (B7): the billing links exist only when the host has billing on
  const account = useRef<HTMLButtonElement>(null);
  const [open, setOpen] = useState(false);
  const [signIn, setSignIn] = useState(false);
  const [token, setToken] = useState('');
  const [tokenOpen, setTokenOpen] = useState(false);
  const [leaving, setLeaving] = useState(false);
  const auth = useAuth();
  const choose = auth.google && !auth.bySession;   // Google and the token side by side, until Google is how you are in
  const view = useViewMode();
  const t = useText();
  // A page that says "sign in" (Home, Inbox) opens this same dialog.
  useEffect(() => {
    const show = (event: Event) => {
      setOpen(false); setToken(''); setTokenOpen((event as CustomEvent<OpenSignInDetail | undefined>).detail?.token === true); setSignIn(true);
    };
    window.addEventListener(openSignInEvent, show);
    return () => window.removeEventListener(openSignInEvent, show);
  }, []);
  // Escape closes the menu from its button as well as from inside it, and returns focus to the button.
  return <div className="shell-user" onKeyDown={event => {
    if (event.key === 'Escape' && open && !event.defaultPrevented) { event.stopPropagation(); setOpen(false); account.current?.focus(); }
  }}>
    <Button ref={account} aria-label="User menu" aria-expanded={open} aria-controls="user-settings" onClick={() => setOpen(!open)}>{t('shell.account')}</Button>
    {open && <div id="user-settings" className="shell-user-panel">
      <LanguageSetting />
      {auth.bySession && <div className="shell-user-who" role="group" aria-label={t('auth.signedInWith')}>
        {auth.name && <strong>{auth.name}</strong>}<span dir="ltr">{auth.email}</span></div>}
      {/* Sign in or Sign out, never both: a stored token counts as signed in. Google is the first way; the token is behind "Other ways". */}
      {!auth.signedIn && auth.google && <GoogleSignInButton />}
      {!auth.signedIn && <Button onClick={() => { setOpen(false); setToken(''); setTokenOpen(auth.google); setSignIn(true); }}>{t(auth.google ? 'auth.otherWays' : 'auth.signIn')}</Button>}
      {!auth.member && <Link className="shell-link" to="/connect" onClick={() => setOpen(false)}>{t('shell.nav.connect')}</Link>}
      {auth.team && auth.bySession && !auth.member && <Link className="shell-link" to="/settings/team" onClick={() => setOpen(false)}>{t('team.menu')}</Link>}
      {billing && !auth.member && <>
        {auth.signedIn && <Link className="shell-link" to="/settings/billing" onClick={() => setOpen(false)}>{t('billing.menu.billing')}</Link>}
        <Link className="shell-link" to="/pricing" onClick={() => setOpen(false)}>{t('billing.menu.pricing')}</Link>
        {auth.signedIn && <Link className="shell-link" to="/affiliate" onClick={() => setOpen(false)}>{t('billing.menu.affiliate')}</Link>}
      </>}
      {operator.data && !operator.isError && <Link className="shell-link" to="/admin" onClick={() => setOpen(false)}>{t('shell.operator')}</Link>}
      {/* Tucked at the bottom of Account for developers & operators: Simple is the default for everyone; Advanced opts into raw IDs & blueprint. */}
      <label className="ui-field">{t('shell.view')}<select aria-label="View" value={view.mode} onChange={event => view.setMode(event.target.value as ViewMode)}>
        <option value="simple">{t('shell.view.simple')}</option><option value="advanced">{t('shell.view.advanced')}</option>
      </select></label>
      {auth.signedIn && <Button aria-busy={leaving} disabled={leaving} onClick={async () => {
        setLeaving(true);
        try { onAuthStatus(await signOut() ? 'Signed out' : 'Sign-out failed'); } finally { setLeaving(false); }
      }}>{t('shell.signOut')}</Button>}
    </div>}
    <Dialog open={signIn} title={t('auth.signIn')} onClose={() => setSignIn(false)} returnFocus={account}>
      {signIn && <SignInLogo />}
      {choose && <div className="auth-choices auth-choices--dialog">
        <GoogleSignInButton autoFocus />
        <Button aria-expanded={tokenOpen} aria-controls="sign-in-token" onClick={() => setTokenOpen(!tokenOpen)}>{t('auth.otherWays')}</Button>
        <SignInTerms />
      </div>}
      {(!choose || tokenOpen) && <form id="sign-in-token" onSubmit={async event => {
        event.preventDefault();
        const saved = await signInWithToken(token);   // one identity: a Google session is ended first
        setToken(''); setSignIn(false); onAuthStatus(saved ? 'Sign-in token saved' : 'Token not saved');
      }}>
        <label className="ui-field">{t('shell.token')}<input data-dialog-autofocus={choose ? undefined : ''} type="password" dir="ltr" autoComplete="off" value={token} onChange={event => setToken(event.target.value)} /></label>
        <p className="ui-secondary">{t('shell.tokenHelp')}</p>
        <div className="ui-actions"><Button onClick={() => setSignIn(false)}>{t('ui.cancel')}</Button><Button type="submit" variant="primary" disabled={!token.trim()}>{t('shell.saveToken')}</Button></div>
      </form>}
      {choose && !tokenOpen && <div className="ui-actions"><Button onClick={() => setSignIn(false)}>{t('ui.cancel')}</Button></div>}
    </Dialog>
  </div>;
}
