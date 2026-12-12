import { expect, test, type Browser, type BrowserContext, type Page } from '@playwright/test';

// Team builders on the real host (tests_e2e/test_team_invites_browser.py): the owner has made an agent and invited MIA as a builder,
// and MIA has signed in, which was joining. In the browser: the owner's Team page shows roles, invites with a role and says what a
// removed builder may still hold; the builder works in Studio's own shell without the owner's controls, and the host refuses the
// owner's routes 403 owner_only; the owner makes the builder a member, and the builder's open page is signed out. Pictures in
// English and Persian, desktop and 390 px, with no sideways scroll on a phone.
const people = JSON.parse(process.env.TEAM_PEOPLE!) as Record<string, { name: string; value: string }[]>;
const builderCookies = JSON.parse(process.env.TEAM_BUILDER!) as { name: string; value: string }[];
const agent = process.env.TEAM_AGENT_ID!;
const shots = process.env.TEAM_SHOTS!;
const PAT = 'pat@example.com';
const LEO = 'leo@example.com';
const MIA = 'mia@example.com';
const VERSIONS = 'Versions';

type Cookies = { name: string; value: string }[];

async function as(browser: Browser, cookies: Cookies, { language = 'en', width = 1440, theme = 'dark' } = {}): Promise<BrowserContext> {
  const context = await browser.newContext({ viewport: { width, height: width < 600 ? 844 : 900 } });
  await context.addCookies(cookies.map(cookie => ({ ...cookie, domain: '127.0.0.1', path: '/', httpOnly: true, sameSite: 'Strict' as const })));
  await context.addInitScript(([language, theme]) => {
    localStorage.setItem('agentogami_studio_language', language); localStorage.setItem('agentogami_theme', theme);
  }, [language, theme]);
  return context;
}

async function pictures(browser: Browser, cookies: Cookies, path: string, name: string, ready: (page: Page) => Promise<void>) {
  for (const [language, width, theme] of [['en', 1440, 'dark'], ['en', 1440, 'light'], ['en', 390, 'dark'], ['fa', 390, 'dark']] as const) {
    const context = await as(browser, cookies, { language, width, theme });
    const page = await context.newPage();
    await page.goto(path);
    await ready(page);
    if (width < 600) expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true);
    await page.screenshot({ path: `${shots}/${name}-${language}-${width}${theme === 'light' ? '-light' : ''}.png`, fullPage: true });
    await context.close();
  }
}

/** What the browser's own fetch gets from the host, with the page's cookie and Origin (a write is same-site). */
async function call(page: Page, method: string, path: string): Promise<{ status: number; code: string | null }> {
  return page.evaluate(async ([method, path]) => {
    const response = await fetch(path, { method, credentials: 'same-origin', headers: { 'content-type': 'application/json' },
                                         body: method === 'GET' ? undefined : '{}' });
    const body = await response.json().catch(() => null) as { code?: string } | null;
    return { status: response.status, code: body?.code ?? null };
  }, [method, path] as const);
}

test('an owner invites with a role, a builder works without the owner controls, and made a member is signed out', async ({ browser }) => {
  // the owner's Team page: roles, an invitation as builder, and the Remove dialog of a builder
  const owner = await (await as(browser, people[PAT])).newPage();
  await owner.goto('/settings/team');
  await expect(owner.getByRole('heading', { name: 'Team', level: 1 })).toBeVisible();
  const list = owner.getByRole('list');
  await expect(list.getByText(MIA)).toBeVisible();
  await expect(list.getByText('Builder', { exact: true })).toBeVisible();
  const roles = owner.getByRole('group', { name: 'Role' });
  await expect(roles.getByRole('button', { name: 'Member' })).toHaveAttribute('aria-pressed', 'true');
  await roles.getByRole('button', { name: 'Builder' }).click();
  await expect(owner.getByText('A builder works on your agents with you', { exact: false })).toBeVisible();
  await owner.getByLabel("Colleague's email").fill(LEO);
  await owner.getByRole('button', { name: 'Invite', exact: true }).click();
  await expect(owner.getByText(`Invitation saved for ${LEO}`, { exact: false })).toBeVisible();
  await expect(list.getByText('Invited as builder')).toBeVisible();
  await pictures(browser, people[PAT], '/settings/team', '11-owner-team-roles', async page => {
    await expect(page.getByText(LEO)).toBeVisible();
  });
  const row = list.getByRole('listitem').filter({ hasText: MIA });
  await row.getByRole('button', { name: 'Remove' }).click();
  const removing = owner.getByRole('dialog', { name: `Remove ${MIA}?` });
  await expect(removing.getByText('rotate webhook signing secrets', { exact: false })).toBeVisible();
  await owner.screenshot({ path: `${shots}/12-remove-builder-en-1440.png` });
  await removing.getByRole('button', { name: 'Cancel' }).click();

  // the builder: Studio's own shell, the owner's agent, none of the owner's controls
  const builder = await (await as(browser, builderCookies)).newPage();
  const refused: string[] = [];
  // the calls refused for the builder's role (403 owner_only); this host's people have no build scope, so its own build-authority
  // refusals, the owner's as much as the builder's, are not about the role
  builder.on('response', async response => {
    if (response.status() !== 403) return;
    const code = await response.json().then((body: { code?: string }) => body.code ?? '', () => '');
    if (code === 'owner_only') refused.push(`${response.request().method()} ${new URL(response.url()).pathname}`);
  });
  await builder.goto('/');
  await expect(builder.getByRole('navigation', { name: 'Main navigation' })).toBeVisible();
  await expect(builder.getByRole('heading', { name: 'Your team', level: 1 })).toHaveCount(0);
  await expect(builder.getByRole('region', { name: 'Team' })).toHaveCount(0);   // no Join banner: already in a team
  // the same agent's settings: the owner has the Delete section, the builder has not
  await owner.goto(`/workspaces/${agent}/agent/settings`);
  await expect(owner.getByText(VERSIONS, { exact: true }).first()).toBeVisible();
  await expect(owner.getByRole('region', { name: 'Delete this agent' }).first()).toBeVisible();
  await builder.goto(`/workspaces/${agent}/agent/settings`);
  await expect(builder.getByText(VERSIONS, { exact: true }).first()).toBeVisible();
  await expect(builder.getByRole('region', { name: 'Delete this agent' })).toHaveCount(0);
  await builder.screenshot({ path: `${shots}/14-builder-agent-settings-en-1440.png`, fullPage: true });
  await builder.waitForTimeout(3000);   // the page's own reads settle
  // Studio asks the host only for what a builder may read: no call is refused 403 owner_only on Home or the agent's pages
  expect(refused).toEqual([]);
  expect((await call(builder, 'GET', '/api/workspaces')).status).toBe(200);
  for (const [method, path] of [['DELETE', `/api/workspaces/${agent}`], ['GET', `/api/workspaces/${agent}/deletion`],
    ['POST', `/api/workspaces/${agent}/export`], ['POST', `/api/workspaces/${agent}/developer-keys`],
    ['PUT', '/api/providers/defaults'], ['POST', '/api/account/team/invites']] as const) {
    expect([method, path, await call(builder, method, path)]).toEqual([method, path, { status: 403, code: 'owner_only' }]);
  }
  await builder.goto('/settings/team');
  await expect(builder.getByText(`${PAT} owns this account and added you as a builder.`)).toBeVisible();
  await expect(builder.getByRole('button', { name: 'Remove' })).toHaveCount(0);
  await expect(builder.getByRole('button', { name: 'Leave team' })).toBeVisible();
  await pictures(browser, builderCookies, '/settings/team', '13-builder-team', async page => {
    await expect(page.getByRole('button', { name: /Leave team|ترک تیم/ })).toBeVisible();
  });

  // the builder has the agent's page open while the owner changes their role
  await builder.goto(`/workspaces/${agent}/agent/design`);
  await expect(builder.getByRole('heading', { name: 'New agent', level: 1 })).toBeVisible();

  // the owner makes the builder a member: the builder's next request is signed out
  await owner.goto('/settings/team');
  await list.getByRole('listitem').filter({ hasText: MIA }).getByRole('button', { name: 'Make member' }).click();
  await owner.getByRole('dialog', { name: `Make ${MIA} a member?` }).getByRole('button', { name: 'Make member' }).click();
  await expect(owner.getByText(`${MIA}'s role is now Member`)).toBeVisible();
  await expect(list.getByRole('listitem').filter({ hasText: MIA }).getByText('Member', { exact: true })).toBeVisible();
  expect((await call(builder, 'GET', '/api/workspaces')).status).toBe(401);
  // the open page's next step meets the ended session: the signed-out home with one sentence of why, never the designer's page with
  // its error boxes; the next page this tab opens says the same
  const ended = "You were signed out. If the team's owner removed you, your access to the team's agents has ended; otherwise sign in again to continue.";
  await builder.getByRole('link', { name: 'Settings', exact: true }).click();
  await expect(builder.getByText(ended)).toBeVisible();
  await expect(builder).toHaveURL(/\/$/);
  // once the ending is known, a typed agent address and a reload are the plain signed-out page: the sentence and sign-in, no message
  // box or template chips, and Studio asks the host for nothing a signed-out person cannot read (no 401 or 404)
  const failed: string[] = [];
  builder.on('response', response => {
    if ([401, 404].includes(response.status()) && new URL(response.url()).pathname.startsWith('/api/'))
      failed.push(`${response.status()} ${response.request().method()} ${new URL(response.url()).pathname}`);
  });
  for (const step of ['typed', 'reload'] as const) {
    if (step === 'typed') await builder.goto(`/workspaces/${agent}/agent/design`);
    else await builder.reload();
    await expect(builder.getByText(ended)).toBeVisible();
    await expect(builder.getByRole('button', { name: 'Continue with Google' })).toBeVisible();
    await builder.waitForTimeout(1500);
    await expect(builder.getByText('Design conversation unavailable')).toHaveCount(0);
    await expect(builder.getByText('The list of pages to choose from could not be loaded')).toHaveCount(0);
    await expect(builder.getByRole('textbox'), `${step}: no message box`).toHaveCount(0);
    await expect(builder.getByRole('button', { name: 'FAQ assistant' }), `${step}: no template chips`).toHaveCount(0);
    await builder.screenshot({ path: `${shots}/15-builder-after-role-change-${step}-en-1440.png`, fullPage: true });
  }
  expect(failed).toEqual([]);

  // someone who never signed in opens an agent's address: the sign-in welcome, no designer page and nothing refused in red
  const visitor = await (await as(browser, [])).newPage();
  await visitor.goto(`/workspaces/${agent}/agent/design`);
  await expect(visitor.getByText('Your agents will appear here after you sign in.')).toBeVisible();
  await expect(visitor.getByRole('alert')).toHaveCount(0);
  await expect(visitor.getByRole('textbox', { name: 'Message your designer' })).toHaveCount(0);
  await visitor.screenshot({ path: `${shots}/16-visitor-agent-page-en-1440.png`, fullPage: true });
});
