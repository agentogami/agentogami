import { expect, test, type Browser, type BrowserContext, type Page } from '@playwright/test';

//  slice 7, on the real host (tests_e2e/test_team_invites_browser.py): a newcomer the owner invited has signed in through the
// host's own routes, which was joining. In the browser: their Studio is the team's agents; the team door admits them to the owner's
// live team agent (the agent itself is not served offline, so the door answers past its person checks); every other page shows their
// home and every owner route the browser can call refuses them 403 member; the owner removes them and their next request is signed out.
const people = JSON.parse(process.env.TEAM_PEOPLE!) as Record<string, { name: string; value: string }[]>;
const member = JSON.parse(process.env.TEAM_MEMBER!) as { name: string; value: string }[];
const agent = process.env.TEAM_AGENT_ID!;
const shots = process.env.TEAM_SHOTS!;
const PAT = 'pat@example.com';
const LEO = 'leo@example.com';
const MIA = 'mia@example.com';

async function as(browser: Browser, cookies: { name: string; value: string }[]): Promise<BrowserContext> {
  const context = await browser.newContext({ viewport: { width: 1440, height: 900 } });
  await context.addCookies(cookies.map(cookie => ({ ...cookie, domain: '127.0.0.1', path: '/', httpOnly: true, sameSite: 'Strict' as const })));
  return context;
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

test('a newcomer who joined by signing in reaches the team chat and nothing else, and is out once the owner removes them', async ({ browser }) => {
  const page = await (await as(browser, member)).newPage();
  const refused: string[] = [];
  page.on('response', response => { if (response.status() === 403) refused.push(`${response.request().method()} ${new URL(response.url()).pathname}`); });
  await page.goto('/');
  await expect(page.getByRole('heading', { name: 'Your team', level: 1 })).toBeVisible();
  await expect(page.getByText(`${PAT} added you to their team.`, { exact: false })).toBeVisible();
  await page.getByRole('link', { name: 'Talk to New agent' }).click();
  await expect(page).toHaveURL(new RegExp(`/workspaces/${agent}/chat$`));
  await expect(page.getByText("The team's owner can read your team chats.")).toBeVisible();
  await expect(page.getByRole('link', { name: 'Team agents' })).toBeVisible();
  await page.screenshot({ path: `${shots}/05-member-team-chat-en-1440.png` });
  await page.waitForTimeout(3000);   // the page's own reads settle (a chat page keeps a connection open, so there is no idle network)
  // the member's pages ask the host only for what a member may read: no call is refused 403 on Home or the team chat
  expect(refused).toEqual([]);
  // the team door admits the member to the owner's team agent: past its person checks (no served agent offline), never 401/403/404
  const door = await call(page, 'GET', `/api/workspaces/${agent}/team-chat/widget/v1/config`);
  expect([401, 403, 404]).not.toContain(door.status);

  // the member route sweep in the browser: every owner page is their home; every owner route refuses them as a member
  for (const path of ['/inbox', '/settings/team', '/settings/models', '/admin', `/workspaces/${agent}/agent/design`, '/usage', '/connect']) {
    await page.goto(path);
    await expect(page.getByRole('heading', { name: 'Your team', level: 1 }), path).toBeVisible();
  }
  const routes: [string, string][] = [
    ['GET', '/api/workspaces'], ['POST', '/api/workspaces'], ['GET', `/api/workspaces/${agent}/status`],
    ['GET', `/api/workspaces/${agent}/designer/live`], ['POST', `/api/workspaces/${agent}/designer/live/public-link`],
    ['GET', '/api/home/digest'], ['GET', '/api/approvals'], ['GET', '/api/admin/people'], ['GET', '/api/account/invitations'],
    ['POST', '/api/account/team/invites'], ['DELETE', `/api/account/team/0123456789abcdef`],   // billing is off on this host: its routes are not there
  ];
  for (const [method, path] of routes) {
    const answer = await call(page, method, path);
    expect(answer, `${method} ${path}`).toEqual({ status: 403, code: 'member' });
  }
  expect((await call(page, 'GET', '/api/team/agents')).status).toBe(200);

  // a team chat the host does not serve (the agent stopped, or none): a signed-in member is not asked to sign in, they are told to ask
  // the agent's owner to start it
  await page.goto('/workspaces/ws_000000000000/chat');
  await expect(page.getByRole('alert')).toHaveText("This team agent is not running now. Ask the agent's owner to start it.");
  await page.goto(`/workspaces/${agent}/chat`);
  await expect(page.getByText("The team's owner can read your team chats.")).toBeVisible();

  // another account's owner is not let through the team door
  const stranger = await (await as(browser, people[LEO])).newPage();
  await stranger.goto('/');
  expect((await call(stranger, 'GET', `/api/workspaces/${agent}/team-chat/widget/v1/config`)).status).toBe(404);

  // the owner removes the member from the Team page
  const owner = await (await as(browser, people[PAT])).newPage();
  await owner.goto('/settings/team');
  await expect(owner.getByText(MIA)).toBeVisible();
  await expect(owner.getByRole('list').getByText('Member', { exact: true })).toBeVisible();   // the person's badge (the invite form's role choice says Member too)
  await owner.getByRole('button', { name: 'Remove', exact: true }).click();
  await owner.getByRole('dialog', { name: `Remove ${MIA}?` }).getByRole('button', { name: 'Remove', exact: true }).click();
  await expect(owner.getByText(`${MIA} removed`)).toBeVisible();

  // their next request is signed out, the team door too
  expect((await call(page, 'GET', '/api/team/agents')).status).toBe(401);
  expect((await call(page, 'GET', `/api/workspaces/${agent}/team-chat/widget/v1/config`)).status).toBe(401);
  // the open page's next step meets the ended session: the signed-out home says the team access may be what ended, and so does the
  // next page this tab opens; the stopped-agent words are not shown to someone signed out
  const ended = "You were signed out. If the team's owner removed you, your access to the team's agents has ended; otherwise sign in again to continue.";
  await page.getByRole('link', { name: 'Team agents' }).click();
  await expect(page).toHaveURL(/\/$/);
  await expect(page.getByText(ended)).toBeVisible();
  await page.goto(`/workspaces/${agent}/chat`);
  await expect(page.getByText(ended)).toBeVisible();
  await page.goto('/');
  await expect(page.getByRole('heading', { name: 'Your team', level: 1 })).toHaveCount(0);
  await page.screenshot({ path: `${shots}/06-removed-member-en-1440.png` });
});
