import { expect, test, type Page, type Request } from '@playwright/test';

// Owner screenshot 2026-10-29: a visitor clicks "Design my agent" on agentogami.com and lands on /new?brief=... signed out. They saw two
// red error cards ("Sign in to send this", "Agents unavailable"). A first visit is a welcome, not a failure: a calm sign-in panel, a quiet
// empty state, the brief kept in the box, nothing sent. The error wording stays for a sign-in that WAS there and stopped working.
const BRIEF = 'An assistant that answers my bakery customers & takes orders';
type Session = { google: boolean; signed_in: boolean; email: string | null; name: string | null };
const OUT: Session = { google: true, signed_in: false, email: null, name: null };
const OUT_NO_GOOGLE: Session = { google: false, signed_in: false, email: null, name: null };
const IN: Session = { google: true, signed_in: true, email: 'sam@example.com', name: 'Sam Rivers' };

async function host(page: Page, initial: Session) {
  const state = { session: { ...initial }, expired: false, starts: [] as URL[], writes: [] as string[] };
  const authed = (request: Request) => !!request.headers()['authorization'] ? false : state.session.signed_in && !state.expired;
  const gate = (json: unknown) => (route: import('@playwright/test').Route) => authed(route.request())
    ? route.fulfill({ json }) : route.fulfill({ status: 401, json: { error: 'unauthorized' } });
  page.on('request', request => { if (request.method() === 'POST' && new URL(request.url()).pathname !== '/api/auth/logout') state.writes.push(new URL(request.url()).pathname); });
  await page.route('**/v1/**', route => route.fulfill({ json: { pending: [], agents: [], workspaces: [], messages: [], choices: [] } }));
  await page.route('**/api/auth/session', route => route.fulfill({ json: state.session }));
  await page.route('**/api/auth/google/start*', route => {
    state.starts.push(new URL(route.request().url()));
    return route.fulfill({ contentType: 'text/html', body: '<!doctype html><title>Google</title><p>Google would ask you to choose an account.</p>' });
  });
  await page.route(url => url.pathname === '/api/inbox', gate({ count: 0, approvals: [], questions: [] }));
  await page.route('**/api/home', gate({ agents: [] }));
  await page.route('**/api/home/transcript', gate({ session_id: 'home:fixture', latest_run_id: null, messages: [] }));
  await page.route('**/api/home/runs', route => authed(route.request()) ? route.fulfill({ status: 202, json: { run_id: 'run-1' } })
    : route.fulfill({ status: 401, json: { error: 'unauthorized' } }));
  await page.route('**/api/workspaces', route => authed(route.request()) ? route.fulfill({ json: { workspace_id: 'ws_123456789abc' } })
    : route.fulfill({ status: 401, json: { error: 'unauthorized' } }));
  await page.route('**/api/admin/tenants', route => route.fulfill({ status: 404, json: { error: 'not found' } }));
  await page.route('**/api/feedback/settings', route => route.fulfill({ json: { deployment: true, effective: true } }));
  return state;
}
const newUrl = `/new?brief=${encodeURIComponent(BRIEF)}`;
const box = (page: Page) => page.getByRole('textbox', { name: 'Talk to your designer' });   // slice 7: /new lands on Home's box
const welcome = (page: Page) => page.getByRole('region', { name: 'Sign in', exact: true });

test('WELCOME signed out on /new?brief=: an inviting sign-in panel, a quiet agents line, no error anywhere, the brief kept, Google returns to the brief', async ({ page }) => {
  const state = await host(page, OUT);
  await page.goto(newUrl);
  await expect(box(page)).toHaveValue(BRIEF);
  await expect(welcome(page).getByRole('link', { name: 'terms of service' })).toHaveAttribute('href', 'https://agentogami.com/legal/terms');
  await expect(welcome(page)).toContainText('Sign in to design your agent. What you wrote is kept.');
  await expect(page.getByRole('heading', { name: 'Your agents will appear here after you sign in.' })).toBeVisible();
  // Not a failure: no alert, no error card, none of the old wording.
  await expect(page.locator('[role="alert"], .ui-error')).toHaveCount(0);
  const body = await page.locator('body').innerText();
  expect(body).not.toMatch(/Sign in to send this|missing or has expired|Agents unavailable/);
  // One way in on the page (no second button in the agents line); Google is the primary action and the token the second choice.
  await expect(page.getByRole('main').getByRole('button', { name: 'Continue with Google', exact: true })).toHaveCount(1);
  await expect(welcome(page).getByRole('button', { name: 'Other ways', exact: true })).toBeVisible();
  await expect(page.locator('.home-agents').getByRole('button')).toHaveCount(0);
  await welcome(page).getByRole('button', { name: 'Continue with Google', exact: true }).click();
  await expect.poll(() => state.starts.length).toBe(1);
  const back = new URL(state.starts[0].searchParams.get('return_to')!, 'http://x');   // the brief survives the round trip
  expect([back.pathname, back.searchParams.get('brief')]).toEqual(['/', BRIEF]);
  expect(state.writes, 'nothing was sent').toEqual([]);
});

test('WELCOME Google off: the panel offers the one Sign in button', async ({ page }) => {
  await host(page, OUT_NO_GOOGLE);
  await page.goto(newUrl);
  await expect(welcome(page).getByRole('button', { name: 'Sign in', exact: true })).toBeVisible();
  await expect(page.getByRole('button', { name: 'Continue with Google' })).toHaveCount(0);
  await expect(page.locator('[role="alert"], .ui-error')).toHaveCount(0);
  await welcome(page).getByRole('button', { name: 'Sign in', exact: true }).click();
  await page.getByRole('dialog', { name: 'Sign in' }).getByLabel('Token').fill('a-new-token');
  await page.getByRole('button', { name: 'Save token', exact: true }).click();
  await expect(box(page)).toHaveValue(BRIEF);   // signing in in place keeps the brief too
});

test('WELCOME a send while signed out shows the same calm panel and sends nothing', async ({ page }) => {
  const state = await host(page, OUT);
  await page.goto('/');
  await box(page).fill('hello there');
  await page.getByRole('button', { name: 'Ask the brain', exact: true }).click();
  await expect(welcome(page)).toBeVisible();
  await expect(page.locator('[role="alert"], .ui-error')).toHaveCount(0);
  await expect(box(page)).toHaveValue('hello there');
  expect(state.writes.filter(path => path !== '/api/home/runs')).toEqual([]);   // only the refused Home message; nothing was created
});

test('WELCOME / is a quiet empty state and the inbox a calm panel, signed out', async ({ page }) => {
  await host(page, OUT);
  await page.goto('/');
  await expect(page.getByRole('heading', { name: 'Your agents will appear here after you sign in.' })).toBeVisible();
  await expect(page.locator('[role="alert"], .ui-error')).toHaveCount(0);
  await page.goto('/inbox');
  await expect(welcome(page)).toContainText('Your approvals and questions will appear here after you sign in.');   // the inbox has no panel of its own, so this one carries the actions
  await expect(welcome(page).getByRole('button', { name: 'Continue with Google', exact: true })).toBeVisible();
  await expect(page.locator('[role="alert"], .ui-error')).toHaveCount(0);
});

test('EXPIRED a Google session that ended while the page was open keeps the error wording', async ({ page }) => {
  const state = await host(page, IN);
  await page.goto(newUrl);
  await expect(box(page)).toHaveValue(BRIEF);
  await expect(page.getByRole('region', { name: 'Sign in', exact: true })).toHaveCount(0);   // signed in: nothing to say
  state.expired = true;   // the host forgot the session (a restart)
  await page.getByRole('button', { name: 'Ask the brain', exact: true }).click();
  const notice = page.getByRole('alert').filter({ hasText: 'Sign in to send this' });
  await expect(notice).toContainText('Your sign-in is missing or has expired. Sign in, then send it again: what you wrote is kept here.');
  await expect(box(page)).toHaveValue(BRIEF);
  await expect(page.getByRole('region', { name: 'Sign in', exact: true })).toHaveCount(0);
});

test('EXPIRED a stored token the host refuses keeps the error wording on the list and on send', async ({ page }) => {
  await host(page, OUT);
  await page.addInitScript(() => localStorage.setItem('agentogami_token', 'old-token'));
  await page.goto(newUrl);
  await expect(page.getByRole('heading', { name: 'Agents unavailable' })).toBeVisible();
  await expect(page.getByText('Your sign-in is missing or has expired. Sign in again to see this.')).toBeVisible();
  await expect(page.getByRole('region', { name: 'Sign in', exact: true })).toHaveCount(0);
  await expect(page.getByRole('heading', { name: 'Your agents will appear here after you sign in.' })).toHaveCount(0);
  // Once the person presses Ask the brain, only one sign-in alert stays on screen (never two side-by-side error cards).
  await page.getByRole('button', { name: 'Ask the brain', exact: true }).click();
  await expect(page.getByRole('alert')).toHaveCount(1);
  await expect(page.getByRole('heading', { name: 'Sign in to send this' })).toBeVisible();
  await expect(page.getByRole('heading', { name: 'Agents unavailable' })).toHaveCount(0);
});

test('WELCOME after the return from Google the brief is still in the box and nothing was sent', async ({ page }) => {
  const state = await host(page, IN);
  await page.goto(newUrl);   // the host sends them back to return_to with a session
  await expect(box(page)).toHaveValue(BRIEF);
  await page.waitForTimeout(400);
  await expect(page.getByRole('region', { name: 'Sign in', exact: true })).toHaveCount(0);
  await expect(page.locator('[role="alert"], .ui-error')).toHaveCount(0);
  await expect(page.getByRole('button', { name: 'Ask the brain', exact: true })).toBeEnabled();
  expect(state.writes, 'nothing was sent by itself').toEqual([]);
});

for (const theme of ['light', 'dark'] as const) {
  test(`WELCOME ${theme}: the signed-out /new?brief= fits desktop and a phone`, async ({ page }, info) => {
    await host(page, OUT);
    await page.addInitScript(() => localStorage.setItem('agentogami_theme', 'system'));
    await page.emulateMedia({ reducedMotion: 'reduce', colorScheme: theme });
    for (const width of [1440, 390]) {
      await page.setViewportSize({ width, height: 900 });
      await page.goto(newUrl);
      await expect(welcome(page)).toBeVisible();
      await expect(page.getByRole('heading', { name: 'Your agents will appear here after you sign in.' })).toBeVisible();
      expect(await page.evaluate(() => document.documentElement.scrollWidth - window.innerWidth), `${width}px scrolls sideways`).toBeLessThanOrEqual(0);
      await page.screenshot({ path: info.outputPath(`signed-out-new-${theme}-${width}.png`), fullPage: true });
    }
  });
}

test('WELCOME Persian: the panel and the empty state are Persian, right to left, and fit a phone', async ({ page }, info) => {
  await host(page, OUT);
  await page.addInitScript(() => localStorage.setItem('agentogami_studio_language', 'fa'));
  await page.setViewportSize({ width: 390, height: 900 });
  await page.goto(newUrl);
  await expect(page.getByRole('region', { name: 'ورود', exact: true })).toContainText('برای طراحی دستیارتان وارد شوید. آنچه نوشته‌اید نگه داشته می‌شود.');
  await expect(page.getByRole('heading', { name: 'دستیارهای شما بعد از ورود اینجا نمایش داده می‌شوند.' })).toBeVisible();
  await expect(page.locator('html')).toHaveAttribute('dir', 'rtl');
  await expect(page.locator('[role="alert"], .ui-error')).toHaveCount(0);
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true);
  await page.screenshot({ path: info.outputPath('signed-out-new-fa-390.png'), fullPage: true });
});
