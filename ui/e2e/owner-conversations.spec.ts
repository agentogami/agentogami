import { expect, test } from '@playwright/test';

// . A customer who signed up (the invite grant: never client staff) owns a live agent with a Try & runs chat; the real host
// answers, its served agent is a stub behind the real deployer. Before  the Conversations tab said only staff may read them and
// Home showed no digest. Started by tests_e2e/test_owner_conversations_browser.py.
const workspace = process.env.OWNER_WORKSPACE!;
const cookies = JSON.parse(process.env.OWNER_COOKIES!) as { name: string; value: string }[];
const shots = process.env.OWNER_SHOTS!;

test('a customer who is not staff reads their own agent’s conversations and sees it in Home’s digest', async ({ page, context }) => {
  await context.addCookies(cookies.map(cookie => ({ ...cookie, domain: '127.0.0.1', path: '/', httpOnly: true, sameSite: 'Strict' as const })));
  const shot = (name: string) => page.screenshot({ path: `${shots}/${name}.png`, fullPage: true });

  await page.goto(`/workspaces/${workspace}/agent/conversations`);
  await expect(page.getByText('Where is my live order?').first()).toBeVisible({ timeout: 30_000 });   // the live agent's
  await expect(page.getByText('When do you open?').first()).toBeVisible();                              // the Try & runs chat
  await expect(page.getByText('Only your team’s staff can read conversations.')).toHaveCount(0);
  await shot('01-conversations');

  await page.goto('/');
  const digest = page.getByRole('region', { name: 'This week across your live agents' });
  await expect(digest).toBeVisible({ timeout: 30_000 });
  await expect(digest.getByRole('link').first()).toHaveAttribute('href', `/workspaces/${workspace}/agent/conversations`);
  await shot('02-home-digest');
});
