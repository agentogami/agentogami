import { expect, test, type Page } from '@playwright/test';

// Issue #112. A person who signed up, under the exact invite grant, on the real page with the scripted model. The step this offline
// harness cannot reach: an agent actually served by the deployer (no Docker here), so Go live stops at "requested" and Stop is the
// real host call.
const base = process.env.INVITED_BASE!;
const workspace = process.env.INVITED_WORKSPACE!;
const cookies = JSON.parse(process.env.INVITED_COOKIES!) as { name: string; value: string }[];
const shots = process.env.INVITED_SHOTS!;

async function say(page: Page, words: string, reply: string) {
  await page.getByRole('textbox', { name: 'Message Brain' }).fill(words);
  await page.getByRole('button', { name: 'Send', exact: true }).click();
  await expect(page.getByText(reply, { exact: false }).last()).toBeVisible({ timeout: 60_000 });
}

async function hostCall(page: Page, path: string, body: unknown) {
  return page.evaluate(async ([path, body]) => {
    const response = await fetch(path as string, { method: 'POST', headers: { 'content-type': 'application/json' },
                                                   credentials: 'same-origin', body: JSON.stringify(body) });
    return { status: response.status, text: await response.text() };
  }, [path, body] as const);
}

test('an invited person designs, builds, self-tests, tries and puts their own agent live', async ({ page, context }) => {
  expect(base).toMatch(/^http:\/\/127\.0\.0\.1:\d+$/);
  await context.addCookies(cookies.map(cookie => ({ ...cookie, domain: '127.0.0.1', path: '/', httpOnly: true, sameSite: 'Strict' as const })));
  const shot = (name: string) => page.screenshot({ path: `${shots}/${name}.png`, fullPage: true });
  await page.goto(`/workspaces/${workspace}/studio`);
  await expect(page.getByRole('textbox', { name: 'Message Brain' })).toBeVisible();
  await shot('01-signed-in-empty');

  await say(page, 'Tell me what it should do', 'Recorded your purpose.');
  await say(page, 'Please make a first draft', 'Your first draft is ready.');
  await shot('02-design');

  await page.getByRole('textbox', { name: 'Message Brain' }).fill('Build it');
  await page.getByRole('button', { name: 'Send', exact: true }).click();
  await expect(page.getByRole('button', { name: 'Approve and build', exact: true })).toBeVisible({ timeout: 60_000 });
  await shot('03-build-card');
  await page.getByRole('button', { name: 'Approve and build', exact: true }).click();
  await expect(page.getByText('Your agent is built.', { exact: false }).last()).toBeVisible({ timeout: 90_000 });
  await say(page, 'Draft the tests', 'Test questions drafted.');
  await say(page, 'Publish the tests', 'Test questions published.');
  await say(page, 'Draft the world', 'Test world drafted.');
  await say(page, 'Publish the world', 'Test world published.');

  await say(page, 'Run the self-test', 'Self-test admitted.');
  await page.goto(`/workspaces/${workspace}/agent/design`);
  // Studio redesign slice 3: Go live is a card in the conversation
  const card = page.getByRole('region', { name: 'Go live', exact: true });
  // the result where it stays: the notice of a finished test goes once the Brain has reported on it
  await expect(page.getByRole('region', { name: 'Test report', exact: true })).toContainText('4 of 4 test questions passed', { timeout: 90_000 });
  await shot('04-self-test-passed');
  // the review needs no second approval once the build card was approved; Go live is the person's one other click.
  await expect(card.getByRole('button', { name: 'Go live', exact: true })).toBeEnabled({ timeout: 20_000 });
  await card.getByRole('button', { name: 'Go live', exact: true }).click();
  // No deployer here (no Docker): the click is recorded and the server is waiting to start it, which the page says.
  await expect(card.getByRole('button', { name: 'Go live', exact: true })).toHaveCount(0, { timeout: 20_000 });
  await shot('05-go-live-requested');

  await page.goto(`/workspaces/${workspace}/agent/try`);
  await page.getByRole('textbox', { name: 'Message your agent' }).fill('When are you open?');
  await page.getByRole('button', { name: 'Send', exact: true }).click();
  await expect(page.getByText('We open at nine.', { exact: false }).last()).toBeVisible({ timeout: 60_000 });
  await shot('06-try-page');

  const stopped = await hostCall(page, `/api/workspaces/${workspace}/designer/live/stop`, { request_id: 'browser-stop' });
  expect(stopped.status, stopped.text).toBe(200);
  await shot('07-after-stop');
});
