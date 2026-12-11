import { useEffect, useSyncExternalStore } from 'react';
import { getApiToken, getAuthSessionState, startAuthSession, subscribeAuthSession, type TeamRole } from '../api/client';
import { useApiAuthRevision } from './useApiAuthRevision';

/** the one answer to "is this person signed in?". True when an access token is stored OR the host says the Google session
 * cookie is valid. Every screen asks here instead of reading the token. The session is read once when the first screen mounts,
 * and again after sign-in, sign-out and token changes (api/client.ts). Until the first read answers, `loaded` is false and the
 * host is treated as having no Google sign-in, which is how Studio looked before. */
export type Auth = {
  loaded: boolean;
  /** The host offers "Continue with Google". */
  google: boolean;
  signedIn: boolean;
  hasToken: boolean;
  /** Signed in by the Google session cookie. */
  bySession: boolean;
  email: string | null;
  name: string | null;
  /** The sign-in was real and stopped working: a token is stored (the host refused it) or a Google session ended in this page. */
  expired: boolean;
  /** A Google session that was valid in this page stopped being valid (a 401 with no token): the session ended under an open screen.
   * Studio then goes to the signed-out home and says so once (App.tsx); a screen that reads this words it as "you were signed out". */
  ended: boolean;
  /** The session that ended was a builder's or a member's of another account's team: the words say the team access may be what ended. */
  endedInTeam: boolean;
  /** The first-visit state: the host has answered, and there is no token and no session. Not an error: a screen welcomes the person. */
  neverSignedIn: boolean;
  /** team invites are on, this person is a member of another account's team (Studio shows the member's shell), and its owner. */
  team: boolean;
  member: boolean;
  /** The person's role in the account they act in: `owner` (also a stored token, which acts as the owner), `builder` (works with
   * the owner's agents, without the owner's controls: deleting, exporting, keys, billing, people), `member`; `null` signed out.
   * An extension item hides itself for builders with `useShown: () => useAuth().role !== 'builder'`. */
  role: TeamRole | null;
  /** A builder: Studio hides what only the owner may do (the host refuses it anyway, 403 `owner_only`). */
  builder: boolean;
  teamOwnerEmail: string | null;
  /** The Google session's person is this deployment's operator: `true`, `false`, or `null` when the host does not say. */
  operator: boolean | null;
  /** A stored token: the host's last session read was asked about this very token (`tokenChecked`), and said whether it is an
   * operator's (`tokenOperator`: `true`, `false`, or `null` when the host does not say). */
  tokenChecked: boolean;
  tokenOperator: boolean | null;
};

export function storedToken(): string {
  try { return getApiToken(); } catch { return ''; } // no storage (private window, preview): no token
}

/** Who this browser is for per-person browser state: the token, else the Google email, else nobody. */
export function authIdentity(): string {
  return storedToken() || getAuthSessionState().session.email || '';
}

/** Whether a read that needs a sign-in may be sent now. Not while the session is unknown (the host's answer comes first) and not when the
 * host offers Google sign-in and nobody is signed in: the host would only answer 401. A host without Google sign-in, or a stored token
 * (the host judges it), reads as before. The page for a signed-out person asks for nothing and says what it says on a 401. */
export function useReadsAllowed(): { allowed: boolean; signedOut: boolean } {
  const { loaded, google, signedIn } = useAuth();
  const signedOut = loaded && google && !signedIn;
  return { allowed: signedIn || (loaded && !google), signedOut };
}

export function useAuth(): Auth {
  useApiAuthRevision(); // a token saved or removed re-renders every reader
  const { loaded, session, ended, endedInTeam, token } = useSyncExternalStore(subscribeAuthSession, getAuthSessionState, getAuthSessionState);
  useEffect(() => { startAuthSession(); }, []);
  const stored = storedToken();
  const hasToken = stored !== '';
  const tokenChecked = hasToken && loaded && token === stored;
  const signedIn = hasToken || session.signed_in;
  // An ending kept from an earlier page of this tab counts once the host has said nobody is signed in (a new sign-in elsewhere clears it).
  const endedNow = ended === true && loaded && !session.signed_in;
  const expired = !session.signed_in && (hasToken || endedNow);
  return { loaded, google: session.google, signedIn, hasToken, bySession: session.signed_in,
    email: session.email, name: session.name, expired, ended: endedNow, endedInTeam: endedNow && endedInTeam === true,
    neverSignedIn: loaded && !signedIn && !expired,
    team: session.team, member: session.signed_in && session.role === 'member',
    role: session.signed_in ? session.role ?? 'owner' : hasToken ? 'owner' : null,
    builder: session.signed_in && session.role === 'builder', teamOwnerEmail: session.team_owner_email,
    operator: session.signed_in ? session.operator : null,
    tokenChecked, tokenOperator: tokenChecked ? session.token_operator : null };
}
