import { Bot, LogIn, type LucideIcon } from 'lucide-react';
import { ApiFixError } from '../api/client';
import { useAuth } from '../hooks/useAuth';
import { useText } from '../i18n';
import { GoogleSignInButton, SignInTerms } from './GoogleSignIn';
import { Button, EmptyState, ErrorState, IconTile } from './ui/primitives';

/** M3 (e2e lane B, 7.3a): a wrong, missing or expired token is a 401. The page then says so and offers the one fix, the
 * Sign in dialog of the Account menu, instead of a bare "unavailable". Any other failure keeps its own wording.
 * when the host offers Google, "Continue with Google" is the main action and the token is the second way.
 * First visit (owner screenshot 2026-10-29): a visitor who never signed in (no token, no session) is not in an error. The same 401 is
 * a welcome: a calm sign-in panel where they were about to send, a quiet empty state where a list would be. The error wording is kept
 * for a sign-in that WAS there and stopped working (`useAuth().expired`). */
export const openSignInEvent = 'agentogami:open-sign-in';
/** `detail.token`: open the dialog with the access-token field already shown. */
export type OpenSignInDetail = { token?: boolean };
export const openSignIn = (detail: OpenSignInDetail = {}) => window.dispatchEvent(new CustomEvent<OpenSignInDetail>(openSignInEvent, { detail }));
export const isAuthFailure = (error: unknown): boolean => error instanceof ApiFixError && error.status === 401;

/** A list the visitor cannot see yet. Expired or wrong sign-in: the error card with the way back in. Never signed in: a quiet empty state
 * that names what will be here, with no button (the sign-in panel on the page, or the Account menu, is the way in). Until the host has
 * said who the visitor is, nothing is drawn (the answer decides which of the two it is). */
export function SignInNeeded({ title, description, signedOut, icon = Bot, withSignIn = false }: {
  title: string; description?: string; signedOut: string; icon?: LucideIcon;
  /** The page has no sign-in panel of its own (the inbox): the welcome carries the sign-in actions instead of being text alone. */
  withSignIn?: boolean;
}) {
  const t = useText();
  const { google, loaded, neverSignedIn, ended, endedInTeam } = useAuth();
  if (!loaded) return null;
  // A session that ended under the open page is not an error wall: one calm sentence and the way back in.
  if (ended) return <WelcomePanel text={t(endedInTeam ? 'auth.endedTeam' : 'auth.ended')} />;
  if (neverSignedIn) return withSignIn ? <WelcomePanel text={signedOut} /> : <EmptyState icon={icon} title={signedOut} />;
  return <ErrorState title={title} description={description ?? t('auth.expired')}>
    {google
      ? <div className="auth-choices"><GoogleSignInButton /><Button onClick={() => openSignIn({ token: true })}>{t('auth.otherWays')}</Button></div>
      : <Button variant="primary" onClick={() => openSignIn()}>{t('auth.signIn')}</Button>}
  </ErrorState>;
}

/** Where the visitor was about to send something. Never signed in: an inviting panel (a normal surface, teal action, no error tone) that
 * says what they wrote is kept. Expired: the error card as before. The page keeps the draft either way; nothing is sent from here. */
export function SignInToSend() {
  const t = useText();
  const { google, loaded, neverSignedIn, ended, endedInTeam } = useAuth();
  if (!loaded) return null;
  if (ended) return <WelcomePanel text={t(endedInTeam ? 'auth.endedTeam' : 'auth.ended')} />;
  if (!neverSignedIn) return <ErrorState title={t('auth.sendTitle')} description={t('auth.sendText')}>
    {google
      ? <div className="auth-choices"><GoogleSignInButton /><Button onClick={() => openSignIn({ token: true })}>{t('auth.otherWays')}</Button></div>
      : <Button variant="primary" onClick={() => openSignIn()}>{t('auth.signIn')}</Button>}
  </ErrorState>;
  return <WelcomePanel text={t('auth.welcome')} />;
}

/** The calm sign-in panel: a normal surface (not an error), teal for the action. */
function WelcomePanel({ text }: { text: string }) {
  const t = useText();
  const { google } = useAuth();
  return <section className="auth-welcome" aria-label={t('auth.signIn')}>
    <IconTile icon={LogIn} />
    <p>{text}</p>
    <div className="auth-choices auth-choices--start">
      {google
        ? <><GoogleSignInButton /><Button onClick={() => openSignIn({ token: true })}>{t('auth.otherWays')}</Button></>
        : <Button variant="primary" onClick={() => openSignIn()}>{t('auth.signIn')}</Button>}
    </div>
    {google && <SignInTerms />}
  </section>;
}
