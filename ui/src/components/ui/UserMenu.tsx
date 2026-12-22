import { useEffect, useRef, useState } from 'react';
import { Link } from 'react-router-dom';
import { ArrowUpRight, ChevronDown } from 'lucide-react';
import { signInWithToken, signOut } from '../../api/client';
import { useAuth } from '../../hooks/useAuth';
import { Badge, Button, Dialog } from './primitives';
import { useTheme } from './theme';
import { useOperatorAccess } from '../../api/operatorClient';
import { useSpendToday } from '../../api/overviewClient';
import { CapacityMark, SpendMark } from '../SpendTodayBanner';
import { useBillingOff, useBillingOn, useBillingStatus } from '../../hooks/useBilling';
import { whole } from '../billingFormat';
import { LanguageSetting, useLanguage, useText, type MessageKey } from '../../i18n';
import { openSignInEvent, type OpenSignInDetail } from '../SignInNeeded';
import { GoogleSignInButton, SignInTerms } from '../GoogleSignIn';
import { Logo, useRevealOnce } from '@agentogami/brand';
import { useProvidersView } from '../../hooks/useProviders';
import { useProviderStatus } from '../ProviderStatusBadge';
import type { ProvidersView } from '../../api/providersClient';
import { extensions } from '../../extensions';
import { useShownItems } from '../../extensions/types';

/** brand.md 15.2: the sign-in dialog is Studio's sign-in screen; the logo's reveal plays there once per visit. Mounted only while the
 * dialog is open, so the reveal is not spent on page load. */
function SignInLogo() {
  return <div className="sign-in-logo"><Logo height={40} state={useRevealOnce('login')} /></div>;
}

export type AuthStatus = 'Sign-in token saved' | 'Signed out' | 'Sign-out failed' | 'Token not saved' | 'Token removed';

export function UserMenu({ onAuthStatus }: { onAuthStatus: (status: AuthStatus) => void }) {
  const operator = useOperatorAccess();
  const spendToday = useSpendToday();
  const billing = useBillingOn();
  const billingOff = useBillingOff();
  const billingStatus = useBillingStatus();
  const { language } = useLanguage();
  const [theme, setTheme] = useTheme();
  const account = useRef<HTMLButtonElement>(null);
  const wrap = useRef<HTMLDivElement>(null);
  const [open, setOpen] = useState(false);
  const [signIn, setSignIn] = useState(false);
  const [token, setToken] = useState('');
  const [tokenOpen, setTokenOpen] = useState(false);
  const [tokenWrong, setTokenWrong] = useState(false);
  const [checking, setChecking] = useState(false);
  const [leaving, setLeaving] = useState(false);
  const auth = useAuth();
  const choose = auth.google && !auth.bySession;
  const t = useText();
  // Models & Providers: read only while the menu is open; a host without the route (or a person who may not read it) has no row.
  const providers = useProvidersView(open && auth.signedIn && !auth.member);
  const extensionLinks = useShownItems(extensions.menuItems);

  const resolvedTheme = theme === 'system'
    ? (typeof document !== 'undefined' && document.documentElement.dataset.theme === 'dark' ? 'dark' : 'light')
    : theme;

  const initial = auth.name
    ? Array.from(auth.name.trim())[0]?.toLocaleUpperCase() ?? 'A'
    : auth.email
      ? Array.from(auth.email.trim())[0]?.toLocaleUpperCase() ?? 'A'
      : 'A';

  useEffect(() => {
    const show = (event: Event) => {
      setOpen(false);
      setToken('');
      setTokenWrong(false);
      setTokenOpen((event as CustomEvent<OpenSignInDetail | undefined>).detail?.token === true);
      setSignIn(true);
    };
    window.addEventListener(openSignInEvent, show);
    return () => window.removeEventListener(openSignInEvent, show);
  }, []);

  useEffect(() => {
    if (!open) return;
    const onPointerDown = (event: MouseEvent) => {
      if (wrap.current && !wrap.current.contains(event.target as Node)) setOpen(false);
    };
    document.addEventListener('mousedown', onPointerDown);
    return () => document.removeEventListener('mousedown', onPointerDown);
  }, [open]);

  return <div ref={wrap} className="shell-user" onKeyDown={event => {
    if (event.key === 'Escape' && open && !event.defaultPrevented) {
      event.stopPropagation();
      setOpen(false);
      account.current?.focus();
    }
  }}>
    <Button
      ref={account}
      className="shell-user-trigger"
      aria-label="User menu"
      aria-expanded={open}
      aria-controls="user-settings"
      onClick={() => setOpen(!open)}
    >
      {auth.signedIn && <span className="shell-user-avatar" data-initial={initial} aria-hidden="true" />}
      <span>{t('shell.account')}</span>
      <ChevronDown aria-hidden="true" />
    </Button>

    {open && <div id="user-settings" className="shell-user-panel">
      {auth.signedIn && (
        // named by how the calls act: a token-signed person is never announced as signed in with Google
        <div className="shell-user-head" role="group" aria-label={t(auth.bySession ? 'auth.signedInWith' : 'shell.user.tokenAuth')}>
          <span className="shell-user-head-avatar" aria-hidden="true">{initial}</span>
          <div className="shell-user-who">
            <strong>{auth.bySession && auth.name ? auth.name : t('shell.user.workspaceOwner')}</strong>
            <span dir="ltr">{auth.bySession && auth.email ? auth.email : t('shell.user.tokenAuth')}</span>
          </div>
        </div>
      )}

      {!auth.signedIn && auth.google && <GoogleSignInButton />}
      {!auth.signedIn && (
        <Button onClick={() => { setOpen(false); setToken(''); setTokenWrong(false); setTokenOpen(auth.google); setSignIn(true); }}>
          {t(auth.google ? 'auth.otherWays' : 'auth.signIn')}
        </Button>
      )}

      {!auth.member && (
        <div className="shell-user-links">
          <Link className="shell-link" to="/usage" onClick={() => setOpen(false)}>
            <span>{t(billingOff ? 'usage.titleSelf' : 'usage.title')}</span>
            {billing && billingStatus.data && typeof billingStatus.data.available === 'number' && (
              <Badge tone="brand">{whole(language, billingStatus.data.available)}</Badge>
            )}
          </Link>
          {providers.data && <ModelsRow view={providers.data} onOpen={() => setOpen(false)} />}
          {auth.team && auth.bySession && (
            <Link className="shell-link" to="/settings/team" onClick={() => setOpen(false)}>{t('team.menu')}</Link>
          )}
          {extensionLinks.map(item => (
            <Link key={item.id} className="shell-link" to={item.to} onClick={() => setOpen(false)}>{t(item.label as MessageKey)}</Link>
          ))}
          {operator.data && !operator.isError && (
            <Link className="shell-link" to="/admin" onClick={() => setOpen(false)}>
              <span>{t('shell.operator')}</span>{spendToday.data && <SpendMark today={spendToday.data} />}
              {spendToday.data?.live_capacity && <CapacityMark capacity={spendToday.data.live_capacity} />}
            </Link>
          )}
          <a className="shell-link" href="https://agentogami.com/docs/" target="_blank" rel="noopener noreferrer" onClick={() => setOpen(false)}>
            <span>{t('shell.user.docs')}</span>
            <ArrowUpRight aria-hidden="true" />
          </a>
        </div>
      )}

      <div className="shell-user-prefs">
        <div className="shell-user-pref-row" role="group" aria-label={t('shell.theme.label')}>
          <span className="shell-user-pref-label">{t('shell.theme.label')}</span>
          <div className="shell-user-theme-pills">
            {([
              ['light', 'shell.theme.light'],
              ['warm', 'shell.theme.warm'],
              ['dark', 'shell.theme.dark'],
            ] as const).map(([mode, labelKey]) => (
              <button
                key={mode}
                type="button"
                className="shell-user-theme-pill"
                aria-pressed={resolvedTheme === mode}
                onClick={() => setTheme(mode)}
              >
                {t(labelKey)}
              </button>
            ))}
          </div>
        </div>
        <LanguageSetting />
      </div>

      {auth.signedIn && (
        <div className="shell-user-foot">
          <Button variant="danger" aria-busy={leaving} disabled={leaving} onClick={async () => {
            setLeaving(true);
            try { onAuthStatus(await signOut() ? 'Signed out' : 'Sign-out failed'); } finally { setLeaving(false); }
          }}>{t('shell.signOut')}</Button>
        </div>
      )}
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
        if (checking) return;
        setChecking(true);
        try {
          const result = await signInWithToken(token);
          // a token the host does not hold is not kept: the dialog stays open and says so (the typed value stays, to correct it)
          if (result === 'refused') { setTokenWrong(true); return; }
          setToken(''); setTokenWrong(false); setSignIn(false); onAuthStatus(result === 'saved' ? 'Sign-in token saved' : 'Token not saved');
        } finally { setChecking(false); }
      }}>
        <label className="ui-field">{t('shell.token')}<input data-dialog-autofocus={choose ? undefined : ''} type="password" dir="ltr" autoComplete="off"
          value={token} aria-invalid={tokenWrong || undefined} aria-describedby={tokenWrong ? 'sign-in-token-wrong' : undefined}
          onChange={event => { setToken(event.target.value); setTokenWrong(false); }} /></label>
        {tokenWrong && <p id="sign-in-token-wrong" role="alert" className="sign-in-token-wrong">{t(auth.google ? 'shell.tokenWrong' : 'shell.tokenWrongSelf')}</p>}
        {/* without Google sign-in the token is the server's own: name where it is set (the refusal above already says it) */}
        {!tokenWrong && <p className="ui-secondary">{t(auth.google ? 'shell.tokenHelp' : 'shell.tokenHelpSelf')}</p>}
        <div className="ui-actions"><Button onClick={() => setSignIn(false)}>{t('ui.cancel')}</Button><Button type="submit" variant="primary" disabled={!token.trim() || checking} aria-busy={checking || undefined}>{t('shell.saveToken')}</Button></div>
      </form>}
      {choose && !tokenOpen && <div className="ui-actions"><Button onClick={() => setSignIn(false)}>{t('ui.cancel')}</Button></div>}
    </Dialog>
  </div>;
}

/** The Account menu's Models & Providers row, with the workspace's model status. */
function ModelsRow({ view, onOpen }: { view: ProvidersView; onOpen: () => void }) {
  const t = useText();
  const status = useProviderStatus(view);
  return <Link className="shell-link" to="/settings/models" onClick={onOpen}>
    <span>{t('models.title')}</span>
    <Badge tone={status.tone} mark={status.tone !== 'brand'}>{status.text}</Badge>
  </Link>;
}
