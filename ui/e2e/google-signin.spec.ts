import { expect, test, type Page, type Request } from '@playwright/test';
import { PHONE, persian, shot } from './e2e-b-lib';

//  (Studio's side of "Continue with Google", invite-only). The host is mocked at the network edge and behaves as the contract says:
//   GET /api/auth/session -> {google, signed_in, email, name}, never 401
//   GET /api/auth/google/start?return_to=<path> -> a full-page navigation (the host 302s to Google)
//   POST /api/auth/logout -> 204 (needs the same-origin Origin)
//   with a session cookie and no Authorization header every other /api read is authenticated; the bearer table is consulted first.

type Session = { google: boolean; signed_in: boolean; email: string | null; name: string | null };
const OFF: Session = { google: false, signed_in: false, email: null, name: null };
const ON: Session = { google: true, signed_in: false, email: null, name: null };
const IN: Session = { google: true, signed_in: true, email: 'sam@example.com', name: 'Sam Rivers' };
const TOKEN = 'fixture-token';

async function host(page: Page, initial: Session, over: { sessionStatus?: number } = {}) {
  const state = { session: { ...initial }, hostRestarted: false, logouts: [] as Record<string, string>[], starts: [] as URL[],
    reads: [] as { path: string; authorization: string | undefined; search: string }[], sessionReads: 0, logoutStatus: 204 };
  const authed = (request: Request) => {
    // The host asks the bearer table first and never looks at the cookie when an Authorization header is sent.
    const bearer = request.headers()['authorization'];
    if (bearer) return bearer === `Bearer ${TOKEN}`;
    return state.session.signed_in && !state.hostRestarted;
  };
  const gate = (json: unknown) => (route: import('@playwright/test').Route) => {
    const url = new URL(route.request().url());
    state.reads.push({ path: url.pathname, authorization: route.request().headers()['authorization'], search: url.search });
    return authed(route.request()) ? route.fulfill({ json }) : route.fulfill({ status: 401, json: { error: 'unauthorized' } });
  };
  await page.route('**/v1/**', route => route.fulfill({ json: { pending: [], agents: [], workspaces: [], messages: [], choices: [] } }));
  await page.route('**/api/auth/session', route => {
    state.sessionReads++;
    return over.sessionStatus ? route.fulfill({ status: over.sessionStatus, json: { error: 'not found' } }) : route.fulfill({ json: state.session });
  });
  await page.route('**/api/auth/google/start*', route => {
    state.starts.push(new URL(route.request().url()));
    return route.fulfill({ contentType: 'text/html', body: '<!doctype html><title>Google</title><p>Google would ask you to choose an account.</p>' });
  });
  await page.route('**/api/auth/logout', route => {
    state.logouts.push({ method: route.request().method(), origin: route.request().headers()['origin'] ?? '' });
    if (state.logoutStatus === 204) state.session = { ...state.session, signed_in: false, email: null, name: null };
    return route.fulfill({ status: state.logoutStatus, body: '' });
  });
  await page.route(url => url.pathname === '/api/inbox', gate({ count: 0, approvals: [], questions: [] }));
  await page.route('**/api/home', gate({ agents: [] }));
  await page.route('**/api/home/transcript', gate({ session_id: 'home:fixture', latest_run_id: null, messages: [] }));
  await page.route('**/api/admin/tenants', route => route.fulfill({ status: 404, json: { error: 'not found' } }));
  await page.route('**/api/feedback/settings', route => route.fulfill({ json: { deployment: true, effective: true } }));
  return state;
}
const menu = (page: Page) => page.getByRole('button', { name: 'User menu' });
const panel = (page: Page) => page.locator('#user-settings');
const google = (scope: Page | ReturnType<Page['locator']>) => scope.getByRole('button', { name: 'Continue with Google', exact: true });
const pageErrors = (page: Page) => { const errors: string[] = []; page.on('pageerror', error => errors.push(error.message)); return errors; };

test('G1 Google off: the token is the only way in, exactly as before', async ({ page }) => {
  const errors = pageErrors(page);
  await host(page, OFF);
  await page.goto('/inbox');
  // Never signed in is a welcome, not an error (owner screenshot 2026-10-29): a calm panel, no alert, one Sign in button.
  const welcome = page.getByRole('region', { name: 'Sign in', exact: true });
  await expect(welcome).toContainText('Your approvals and questions will appear here after you sign in.');
  await expect(page.getByRole('alert')).toHaveCount(0);
  await expect(welcome.getByRole('button', { name: 'Sign in', exact: true })).toBeVisible();
  await expect(google(page)).toHaveCount(0);
  await expect(page.getByRole('button', { name: 'Other ways' })).toHaveCount(0);
  await menu(page).click();
  await expect(google(panel(page))).toHaveCount(0);
  await panel(page).getByRole('button', { name: 'Sign in', exact: true }).click();
  const dialog = page.getByRole('dialog', { name: 'Sign in', exact: true });
  await expect(dialog.getByLabel('Token', { exact: true })).toBeVisible();
  await expect(google(dialog)).toHaveCount(0);
  expect(errors).toEqual([]);
});

test('G2 a host without the session route (older host) or a failing one is treated as Google off', async ({ page }) => {
  await host(page, ON, { sessionStatus: 404 });
  await page.goto('/inbox');
  await expect(page.getByRole('region', { name: 'Sign in', exact: true }).getByRole('button', { name: 'Sign in', exact: true })).toBeVisible();
  await expect(google(page)).toHaveCount(0);
});

test('G3 Google on and signed out: Continue with Google is the main action and goes to the host start with the path to come back to', async ({ page }) => {
  const errors = pageErrors(page);
  const state = await host(page, ON);
  await page.goto('/inbox?tab=waiting');
  const alert = page.getByRole('region', { name: 'Sign in', exact: true });   // a calm panel for a first visit, not an alert (owner screenshot 2026-10-29)
  await expect(google(alert)).toBeVisible();
  await expect(alert.getByRole('button', { name: 'Other ways', exact: true })).toBeVisible();
  await expect(alert.getByRole('button', { name: 'Sign in', exact: true })).toHaveCount(0);
  await shot(page, 'g3-signin-needed-desktop');
  await google(alert).click();
  await expect(page.getByText('Google would ask you to choose an account.')).toBeVisible();   // a full-page navigation, not a fetch
  expect(state.starts).toHaveLength(1);
  expect(state.starts[0].pathname).toBe('/api/auth/google/start');
  expect(state.starts[0].searchParams.get('return_to')).toBe('/inbox?tab=waiting');
  expect(errors).toEqual([]);
});

test('G4 the Account menu offers Google first and the token second; the token still signs in with a bearer header', async ({ page }) => {
  const state = await host(page, ON);
  await page.goto('/');
  await menu(page).click();
  await expect(google(panel(page))).toBeVisible();
  await expect(panel(page).getByRole('button', { name: 'Sign out' })).toHaveCount(0);
  await panel(page).getByRole('button', { name: 'Other ways', exact: true }).click();
  const dialog = page.getByRole('dialog', { name: 'Sign in', exact: true });
  await expect(google(dialog)).toBeVisible();
  await expect(dialog.getByLabel('Token', { exact: true })).toBeVisible();
  await shot(page, 'g4-dialog-desktop');
  await dialog.getByLabel('Token', { exact: true }).fill(TOKEN);
  await dialog.getByRole('button', { name: 'Save token', exact: true }).click();
  await expect(page.locator('.ui-toast').getByRole('status')).toHaveText('Sign-in token saved');
  await expect.poll(() => state.reads.some(read => read.path === '/api/inbox' && read.authorization === `Bearer ${TOKEN}`)).toBe(true);
  // Signed in by the token: the menu offers Sign out, and signing out clears the token without asking the host to end a Google session.
  await menu(page).click();
  await panel(page).getByRole('button', { name: 'Sign out', exact: true }).click();
  await expect(page.locator('.ui-toast').getByRole('status')).toHaveText('Signed out');
  expect(await page.evaluate(() => localStorage.getItem('agentogami_token'))).toBeNull();
  expect(state.logouts).toEqual([]);
});

test('G4b signing in names what it agrees to: the sign-in dialog links the terms and the privacy policy on the public site', async ({ page }) => {
  await host(page, ON);
  await page.goto('/');
  await menu(page).click();
  await panel(page).getByRole('button', { name: 'Other ways', exact: true }).click();
  const note = page.getByRole('dialog', { name: 'Sign in', exact: true }).getByTestId('sign-in-terms');
  await expect(note.getByRole('link', { name: 'terms of service' })).toHaveAttribute('href', 'https://agentogami.com/terms');
  await expect(note.getByRole('link', { name: 'privacy policy' })).toHaveAttribute('href', 'https://agentogami.com/privacy');
});

test('G5 signed in by the Google session: who you are, no token or access_token on any call, and Sign out ends the session', async ({ page }) => {
  const errors = pageErrors(page);
  const state = await host(page, IN);
  await page.goto('/inbox');
  await expect(page.getByRole('heading', { name: 'Inbox', level: 1 })).toBeVisible();
  await menu(page).click();
  const who = panel(page).getByRole('group', { name: 'Signed in with Google' });
  await expect(who).toContainText('Sam Rivers');
  await expect(who).toContainText('sam@example.com');
  await expect(google(panel(page))).toHaveCount(0);
  await expect(panel(page).getByRole('button', { name: 'Sign in', exact: true })).toHaveCount(0);
  await shot(page, 'g5-menu-signed-in-desktop');
  expect(state.reads.length).toBeGreaterThan(0);
  for (const read of state.reads) { expect(read.authorization, read.path).toBeUndefined(); expect(read.search, read.path).not.toContain('access_token'); }
  await panel(page).getByRole('button', { name: 'Sign out', exact: true }).click();
  await expect(page.locator('.ui-toast').getByRole('status')).toHaveText('Signed out');
  expect(state.logouts).toHaveLength(1);
  expect(state.logouts[0].method).toBe('POST');
  // The signed-out state: Google is offered again, the person's email is gone, and the page says sign-in is needed.
  await menu(page).click();
  await expect(google(panel(page))).toBeVisible();
  await expect(panel(page).getByRole('group', { name: 'Signed in with Google' })).toHaveCount(0);
  await expect(page.getByText('sam@example.com')).toHaveCount(0);
  await expect(google(page.getByRole('region', { name: 'Sign in', exact: true }))).toBeVisible();   // signed out on purpose: the calm panel, not an error
  expect(errors).toEqual([]);
});

test('G6 a refused sign-out is said, and you stay signed in', async ({ page }) => {
  const state = await host(page, IN);
  state.logoutStatus = 500;
  await page.goto('/');
  await menu(page).click();
  await panel(page).getByRole('button', { name: 'Sign out', exact: true }).click();
  await expect(page.locator('.ui-toast').getByRole('status')).toHaveText('Could not sign out. Try again.');
  await expect(panel(page).getByRole('group', { name: 'Signed in with Google' })).toContainText('sam@example.com');
});

test('G7 the host forgets the session (a restart): the next 401 shows the signed-out state with the Google button, not an error wall', async ({ page }) => {
  const errors = pageErrors(page);
  const state = await host(page, IN);
  await page.goto('/');
  await menu(page).click();
  await expect(panel(page).getByRole('group', { name: 'Signed in with Google' })).toContainText('sam@example.com');
  await page.keyboard.press('Escape');
  state.hostRestarted = true;                        // the cookie is no longer known; the session route would now say signed_out, but nothing asked it
  await page.getByRole('link', { name: /^Inbox/ }).click();
  // The session ended under an open page: Studio goes to the signed-out home with one sentence, not an error wall.
  await expect(page.getByText('You were signed out. Sign in again to continue.')).toBeVisible();
  await expect(page.getByRole('alert')).toHaveCount(0);
  await expect(google(page.getByRole('region', { name: 'Sign in', exact: true }))).toBeVisible();
  await menu(page).click();
  await expect(google(panel(page))).toBeVisible();
  await expect(panel(page).getByRole('group', { name: 'Signed in with Google' })).toHaveCount(0);
  await expect(panel(page).getByRole('button', { name: 'Sign out' })).toHaveCount(0);
  expect(errors).toEqual([]);
});

test('G12 a stale token left in the browser does not override the Google session: it is dropped and the person stays signed in', async ({ page }) => {
  const errors = pageErrors(page);
  const state = await host(page, IN);
  await page.addInitScript(() => {   // once only: a reload must not put the old token back
    if (sessionStorage.getItem('seeded')) return;
    sessionStorage.setItem('seeded', '1');
    localStorage.setItem('agentogami_token', 'rotated-old-token');
  });
  await page.goto('/inbox');
  await expect(page.getByRole('heading', { name: 'Inbox', level: 1 })).toBeVisible();
  await expect(page.getByRole('alert').filter({ has: page.getByRole('heading', { name: 'Inbox is unavailable' }) })).toHaveCount(0);   // no loop back to Continue with Google
  await expect.poll(() => page.evaluate(() => localStorage.getItem('agentogami_token'))).toBeNull();
  // The removal is said, once.
  await expect(page.locator('.ui-toast').getByRole('status')).toHaveText('Signed in with Google. The saved access token was removed.');
  await expect(page.locator('.ui-toast')).toHaveCount(1);
  await menu(page).click();
  await expect(panel(page).getByRole('group', { name: 'Signed in with Google' })).toContainText('sam@example.com');
  await expect(google(panel(page))).toHaveCount(0);
  // From here on every call rides the cookie alone.
  const before = state.reads.length;
  await page.reload();
  await expect(page.getByRole('heading', { name: 'Inbox', level: 1 })).toBeVisible();
  await expect.poll(() => state.reads.length).toBeGreaterThan(before);
  for (const read of state.reads.slice(before)) expect(read.authorization, read.path).toBeUndefined();
  expect(errors).toEqual([]);
});

test('G12b a normal Google sign-in with no stored token shows no notice about a token', async ({ page }) => {
  await host(page, IN);
  await page.goto('/inbox');
  await expect(page.getByRole('heading', { name: 'Inbox', level: 1 })).toBeVisible();
  await menu(page).click();
  await expect(panel(page).getByRole('group', { name: 'Signed in with Google' })).toContainText('sam@example.com');
  // The email is shown from the session read; a notice would be raised in the same step.
  await expect(page.locator('.ui-toast')).toHaveCount(0);
});

test('G13 pasting a token while signed in by Google leaves one identity: the Google session is ended first and the token is the one in use', async ({ page }) => {
  const state = await host(page, IN);
  await page.goto('/');
  await menu(page).click();
  await expect(panel(page).getByRole('group', { name: 'Signed in with Google' })).toContainText('sam@example.com');
  await page.keyboard.press('Escape');
  await page.evaluate(() => window.dispatchEvent(new CustomEvent('agentogami:open-sign-in', { detail: { token: true } })));
  const dialog = page.getByRole('dialog', { name: 'Sign in', exact: true });
  await expect(google(dialog)).toHaveCount(0);                    // already in with Google: only the token is on offer
  await dialog.getByLabel('Token', { exact: true }).fill(TOKEN);
  await dialog.getByRole('button', { name: 'Save token', exact: true }).click();
  await expect(page.locator('.ui-toast').getByRole('status')).toHaveText('Sign-in token saved');
  expect(state.logouts).toHaveLength(1);
  expect(await page.evaluate(() => localStorage.getItem('agentogami_token'))).toBe(TOKEN);   // the token was kept, not dropped for the session
  await menu(page).click();
  await expect(panel(page).getByRole('group', { name: 'Signed in with Google' })).toHaveCount(0);   // the menu names nobody the calls do not act as
  await expect(panel(page).getByRole('button', { name: 'Sign out', exact: true })).toBeVisible();
  await expect.poll(() => state.reads.some(read => read.authorization === `Bearer ${TOKEN}`)).toBe(true);
  await page.reload();
  await expect(menu(page)).toBeVisible();
  await expect.poll(() => state.reads.at(-1)?.authorization).toBe(`Bearer ${TOKEN}`);
  expect(await page.evaluate(() => localStorage.getItem('agentogami_token'))).toBe(TOKEN);
});

const reasons: [string, string][] = [
  ['google_cancelled', 'Google sign-in was cancelled. Choose Continue with Google to try again.'],
  ['google_flow', 'The Google sign-in took too long or was started in another tab. Try again.'],
  ['google_refused', 'Google did not accept the sign-in. Try again.'],
  ['google_unavailable', 'Google did not answer. Try again in a moment.'],
  ['google_unverified', "This Google account's email is not verified, so it can't be used here. Verify it with Google, then try again."],
  ['not_invited', "This Google account isn't on the invite list. Ask the workspace owner to add it."],
  ['rate_limited', 'Too many sign-in attempts. Wait a few minutes, then try again.'],
  ['signup_removed', 'An admin removed this Google account from Studio. Ask the owner to add it back.'],
  ['signup_address', "This Google account's address can't be used to sign up here. Try another Google account."],
  ['signup_closed', "Sign-up isn't available right now. Try again later, or ask the owner to invite you."],
  ['something_new', "Google sign-in didn't finish. Try again."],
];
for (const [code, message] of reasons) {
  test(`G8 signin_error=${code} says it in words and leaves the address clean`, async ({ page }) => {
    await host(page, ON);
    await page.goto(`/?signin_error=${code}&keep=1`);
    const notice = page.getByRole('alert').filter({ hasText: message });
    await expect(notice).toBeVisible();
    await expect(page.getByText(code, { exact: false })).toHaveCount(0);       // the raw code is never shown
    await expect.poll(() => new URL(page.url()).search).toBe('?keep=1');
    await page.reload();
    await expect(page.getByRole('alert').filter({ hasText: message })).toHaveCount(0);   // a reload does not repeat it
    await page.goto(`/?signin_error=${code}`);
    await page.getByRole('alert').filter({ hasText: message }).getByRole('button', { name: 'Dismiss' }).click();
    await expect(page.getByRole('alert').filter({ hasText: message })).toHaveCount(0);
  });
}

test('G9 the sign-in error and the return path: the failed code is not carried into the next try', async ({ page }) => {
  const state = await host(page, ON);
  await page.goto('/inbox?signin_error=not_invited');
  await expect(page.getByRole('alert').filter({ hasText: "isn't on the invite list" })).toBeVisible();
  await google(page.getByRole('region', { name: 'Sign in', exact: true })).click();
  await expect(page.getByText('Google would ask you to choose an account.')).toBeVisible();
  expect(state.starts[0].searchParams.get('return_to')).toBe('/inbox');
});

test('G10 Persian: the button, the menu and the errors are in Persian, right to left, on a phone', async ({ page }) => {
  await persian(page);
  await page.setViewportSize(PHONE);
  await host(page, ON);
  await page.goto('/inbox?signin_error=not_invited');
  await expect(page.getByRole('alert').filter({ hasText: 'این حساب گوگل در فهرست دعوت‌شدگان نیست' })).toBeVisible();
  await expect(page.getByRole('button', { name: 'ادامه با گوگل', exact: true })).toBeVisible();
  await expect(page.getByRole('button', { name: 'راه‌های دیگر', exact: true })).toBeVisible();
  await shot(page, 'g10-fa-phone');
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true);
});

for (const scheme of ['light', 'dark'] as const) {
  test(`G11 ${scheme} mode, phone and desktop: the sign-in surfaces fit and the keyboard reaches Continue with Google`, async ({ page }) => {
    await page.emulateMedia({ colorScheme: scheme });
    await page.addInitScript(value => localStorage.setItem('agentogami_theme', value), scheme);
    await host(page, ON);
    for (const size of [PHONE, { width: 1440, height: 900 }]) {
      await page.setViewportSize(size);
      await page.goto('/inbox?signin_error=google_refused');
      await expect(google(page.getByRole('region', { name: 'Sign in', exact: true }))).toBeVisible();
      expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth), `${size.width}px has no sideways scroll`).toBe(true);
      await shot(page, `g11-${scheme}-${size.width}`);
    }
    await page.getByRole('region', { name: 'Sign in', exact: true }).getByRole('button', { name: 'Other ways' }).focus();
    await page.keyboard.press('Enter');
    const dialog = page.getByRole('dialog', { name: 'Sign in', exact: true });
    await expect(google(dialog)).toBeFocused();                                   // the dialog starts on the main action
    await page.keyboard.press('Tab');
    await expect(dialog.getByRole('button', { name: 'Other ways' })).toBeFocused();
    await shot(page, `g11-${scheme}-dialog`);
  });
}

// UI review 2026-11-29, quick win 1: the website's "Sign in" goes to `/`. A visitor who never signed in sees the sign-in card there (as /new
// shows it), with Google first and the token behind "Other ways", a wording a developer idea does not lead with.
test('quick win 1: a visitor on / sees the sign-in card with Google first and "Other ways" for the token', async ({ page }) => {
  const errors = pageErrors(page);
  await host(page, ON);
  await page.goto('/');
  const card = page.getByRole('region', { name: 'Sign in', exact: true });
  await expect(card).toBeVisible();
  await expect(google(card)).toBeVisible();
  await expect(card.getByRole('button', { name: 'Other ways', exact: true })).toBeVisible();
  await expect(page.getByText('Use an access token')).toHaveCount(0);
  await card.getByRole('button', { name: 'Other ways', exact: true }).click();
  await expect(page.getByRole('dialog', { name: 'Sign in', exact: true }).getByLabel('Token', { exact: true })).toBeVisible();
  expect(errors).toEqual([]);
});

// Quick win 2: the Account menu offers Sign in or Sign out, never both, and has no Theme select. Since the shell redesign the menu
// holds the theme as one row of pills (Porcelain, Warm, Dark: Warm is chosen only there) beside the moon button's light/dark switch,
// so the check is that there is no Theme select and exactly one pill is the current theme.
test('quick win 2: the Account menu shows Sign in or Sign out, never both, and no Theme select', async ({ page }) => {
  await host(page, OFF);
  await page.goto('/');
  await menu(page).click();
  await expect(panel(page).getByRole('button', { name: 'Sign in', exact: true })).toBeVisible();
  await expect(panel(page).getByRole('button', { name: 'Sign out' })).toHaveCount(0);
  await expect(panel(page).getByRole('combobox', { name: 'Theme' })).toHaveCount(0);
  await expect(panel(page).getByRole('group', { name: 'Theme', exact: true }).getByRole('button', { pressed: true })).toHaveCount(1);
  await page.keyboard.press('Escape');
  // a stored token counts as signed in: Sign out only, with no Sign in beside it
  await page.evaluate(token => localStorage.setItem('agentogami_token', token), TOKEN);
  await page.reload();
  await menu(page).click();
  await expect(panel(page).getByRole('button', { name: 'Sign out', exact: true })).toBeVisible();
  await expect(panel(page).getByRole('button', { name: 'Sign in' })).toHaveCount(0);
  await expect(panel(page).getByRole('button', { name: 'Other ways' })).toHaveCount(0);
  await expect(google(panel(page))).toHaveCount(0);
  await expect(panel(page).getByRole('combobox', { name: 'Theme' })).toHaveCount(0);
  await expect(panel(page).getByRole('group', { name: 'Theme', exact: true }).getByRole('button', { pressed: true })).toHaveCount(1);
  await expect(page.getByRole('button', { name: 'Switch light or dark mode' })).toBeVisible();
});
