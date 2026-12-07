import { expect, test } from '@playwright/test';
import { visibleTextProblems } from '../src/components/ui/plain-words.mjs';

test('T05.28b native Inbox shares decisions, Escape, stale expiry and recoverable question replies', async ({ page }, info) => {
  const base = process.env.INBOX_NATIVE_BASE!;
  const token = process.env.INBOX_NATIVE_TOKEN!;
  const source = process.env.INBOX_NATIVE_QUESTION!;
  const writes: { path: string; body: unknown }[] = [];
  let successor = '';
  await page.clock.install({ time: new Date(process.env.INBOX_NATIVE_TIME!) });
  await page.addInitScript(value => localStorage.setItem('agentogami_token', value), token);
  // Legacy Home/designer chrome is peripheral. Every Inbox, decision, run,
  // context and reply goes to the real native host and isolated Postgres.
  await page.route('**/v1/**', route => route.fulfill({ json: { pending: [], agents: [], workspaces: [], choices: [] } }));
  await page.route(url => url.pathname.startsWith('/api/'), async route => {
    const request = route.request();
    const url = new URL(request.url());
    const response = await route.fetch({ url: base + url.pathname + url.search });
    if (request.method() === 'POST') {
      writes.push({ path: url.pathname, body: request.postDataJSON() });
      if (url.pathname.includes('/sessions/')) {
        expect(response.status()).toBe(202);
        successor = (await response.json()).run_id;
        await route.abort('failed'); // Admission committed; simulate a lost 202.
        return;
      }
    }
    await route.fulfill({ response });
  });
  await page.goto('/');
  const inboxLink = page.getByRole('navigation', { name: 'Main navigation' }).getByRole('link', { name: /Inbox, 4/ });
  await expect(inboxLink).toBeVisible();
  await inboxLink.click();
  await expect(page.getByRole('heading', { name: 'Inbox', exact: true })).toBeVisible();
  // 04.99 / 05.55: the owner's weekly alert and review-set count, in plain words, in both themes and at phone width.
  const checkWorkspace = process.env.INBOX_NATIVE_CHECKS!;
  // Brain-first design D: views on the left, the list in the middle, the picked request on the right.
  const views = page.getByRole('navigation', { name: 'Inbox views' });
  const list = page.getByRole('list', { name: 'Requests' });
  const detail = page.getByRole('region', { name: 'Request details' });
  const row = (text: string) => list.getByRole('listitem').filter({ hasText: text });
  await views.getByRole('button', { name: /^Checks and comments/ }).click();
  await row('2 questions failed this week').getByRole('button').click();
  const weekly = detail;
  const comments = detail;
  await expect(weekly.getByText('This week\u2019s check failed 2 questions:', { exact: true })).toBeVisible();
  await expect(weekly.getByText('Where is my order?', { exact: true })).toBeVisible();
  await expect(weekly.getByText('Can I return a gift?', { exact: true })).toBeVisible();
  await expect(weekly.getByRole('link', { name: 'See the quality results' })).toHaveAttribute('href', `/workspaces/${checkWorkspace}/agent/quality`);
  await row('3 comments are waiting for your review.').getByRole('button').click();
  await expect(comments.getByText('3 comments are waiting for your review.', { exact: true })).toBeVisible();
  await expect(comments.getByRole('link', { name: 'Review comments' })).toHaveAttribute('href', `/workspaces/${checkWorkspace}/agent/quality`);
  for (const [size, theme] of [[{ width: 390, height: 844 }, 'dark'], [{ width: 1280, height: 800 }, 'light']] as const) {
    await page.setViewportSize(size);
    await page.emulateMedia({ colorScheme: theme });
    const text = await page.locator('body').innerText();
    expect(visibleTextProblems(text, JSON.parse(process.env.INBOX_NATIVE_WORKSPACES!)), `${size.width} ${theme}`).toEqual([]);
    expect(text).not.toMatch(/\bws_[0-9a-f]{8,}\b/i);
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), `sideways scroll at ${size.width}`).toBe(true);
    expect(await page.locator('section.inbox-desk').evaluate(el => el.scrollWidth <= el.clientWidth),
      `the Inbox scrolls sideways inside its own box at ${size.width}`).toBe(true);
    await page.screenshot({ path: info.outputPath(`inbox-checks-${size.width}-${theme}.png`), fullPage: true });
  }
  await page.setViewportSize({ width: 1280, height: 720 });
  await views.getByRole('button', { name: /^Needs you/ }).click();
  const first = row('Count report words');
  const question = row('Which report?');
  await expect(first.getByText('Report assistant', { exact: true })).toBeVisible();
  await expect(question.getByText('Report assistant', { exact: true })).toBeVisible();
  // Rename through the real metadata endpoint; both card types follow the
  // next ordinary Inbox poll, and a fresh page reads the same canonical names.
  for (const workspace of JSON.parse(process.env.INBOX_NATIVE_WORKSPACES!) as string[]) {
    const renamed = await page.request.put(base + `/api/workspaces/${encodeURIComponent(workspace)}/name`, {
      headers: { Authorization: `Bearer ${token}` }, data: { name: 'Renamed report assistant' },
    });
    expect(renamed.status()).toBe(200);
  }
  await page.clock.fastForward(5001);
  await expect(first.getByText('Renamed report assistant', { exact: true })).toBeVisible();
  await expect(question.getByText('Renamed report assistant', { exact: true })).toBeVisible();
  await page.reload();
  await expect(first.getByText('Renamed report assistant', { exact: true })).toBeVisible();
  await expect(question.getByText('Renamed report assistant', { exact: true })).toBeVisible();
  await page.screenshot({ path: info.outputPath('inbox-canonical-names-after-reload.png'), fullPage: true });
  await first.getByRole('button').click();
  await detail.getByRole('button', { name: 'Review action', exact: true }).click();
  const dialog = page.getByRole('dialog', { name: 'Review action', exact: true });
  await dialog.getByRole('button', { name: 'Allow once', exact: true }).press('Escape');
  await expect(dialog).not.toBeVisible();
  expect(writes).toEqual([]);
  const stillPending = await page.request.get(base + '/api/approvals', { headers: { Authorization: `Bearer ${token}` } });
  expect((await stillPending.json()).length).toBe(3);
  await detail.getByRole('button', { name: 'Review action', exact: true }).click();
  await dialog.getByRole('button', { name: 'Allow once', exact: true }).click();
  await expect(dialog.getByText('You allowed Count report words once.', { exact: true })).toBeVisible();
  expect(writes[0].body).toEqual({ decision: 'approve', revision: 0 });
  await dialog.getByRole('link', { name: 'Open run', exact: true }).click();
  await expect(page.getByText('Approved action completed.', { exact: true })).toBeVisible();
  await expect(page.getByText('Saved', { exact: true })).toBeVisible();
  await page.goto('/inbox');
  await row('Count changed words').getByRole('button').click();
  await detail.getByRole('button', { name: 'Review action', exact: true }).click();
  const canonical = await page.request.get(base + '/api/approvals', { headers: { Authorization: `Bearer ${token}` } });
  const changed = (await canonical.json()).find((row: { description: string }) => row.description === 'Count changed words');
  const denied = await page.request.post(base + `/api/approvals/${changed.approval_id}`, {
    headers: { Authorization: `Bearer ${token}` }, data: { decision: 'deny', revision: changed.revision },
  });
  expect(denied.status()).toBe(200);
  await dialog.getByRole('button', { name: 'Allow once', exact: true }).click();
  await expect(dialog.getByRole('alert')).toContainText('This approval changed.');
  await expect(dialog.getByText(/You allowed/)).toHaveCount(0);
  await dialog.getByRole('button', { name: 'Close review', exact: true }).click();
  await row('Count expiring words').getByRole('button').click();
  await detail.getByRole('button', { name: 'Review action', exact: true }).click();
  await page.clock.fastForward(3_600_001);
  await expect(dialog.getByRole('timer')).toHaveText('Expired');
  await expect(dialog.getByRole('button', { name: 'Allow once', exact: true })).toBeDisabled();
  expect(writes.filter(row => row.path.startsWith('/api/approvals/'))).toHaveLength(2);
  await page.screenshot({ path: info.outputPath('inbox-expired.png'), fullPage: true });
  await dialog.getByRole('button', { name: 'Close review', exact: true }).click();
  await question.getByRole('button').click();
  await detail.getByRole('link', { name: 'Answer question', exact: true }).click();
  await expect(page).toHaveURL(new RegExp(`run=${source}`));
  await page.getByLabel('Something else', { exact: true }).fill('Keep this exact answer');
  await page.getByRole('button', { name: 'Send answer', exact: true }).click();
  await expect(page.getByRole('alert')).toContainText('Answer not confirmed');
  expect(successor).toBeTruthy();
  await page.reload();
  await page.getByRole('button', { name: 'Open continued conversation', exact: true }).click();
  await expect(page.getByText('Native inbox reply saved.', { exact: true })).toBeVisible();
  await page.goto('/inbox');
  // Wait for the real projection, rather than accepting zero question links
  // while its loading skeleton is still on screen. Also drains the transport.
  await expect(page.getByRole('navigation', { name: 'Main navigation' }).getByRole('link', {
    name: 'Inbox, 1 approvals and questions pending', exact: true,
  })).toBeVisible();
  // The answered question is gone from the list (a link named "Answer question" lives only in the detail, so counting it proves nothing).
  await expect(list.getByText('Which report?')).toHaveCount(0);
  expect(writes.filter(row => row.path.includes('/sessions/')).map(row => row.body)).toEqual([
    { input: 'Keep this exact answer', mode: 'chat', request_key: `question:${source}` },
  ]);
  await expect(page.getByText(/ws_[0-9a-f]{12}|inbox-native-|private words|workspace|BUILD DIRTY|LEDGER UNAVAILABLE/)).toHaveCount(0);
  await page.getByRole('button', { name: 'User menu', exact: true }).click();
  await page.getByRole('button', { name: 'Sign in', exact: true }).click();
  await page.getByLabel('Token', { exact: true }).fill(process.env.INBOX_NATIVE_OTHER_TOKEN!);
  await page.getByRole('button', { name: 'Save token', exact: true }).click();
  await expect(page.getByRole('navigation', { name: 'Main navigation' }).getByRole('link', {
    name: 'Inbox, 0 approvals and questions pending', exact: true,
  })).toBeVisible();
  await expect(page.getByRole('heading', { name: 'No approvals or questions pending', exact: true })).toBeVisible();
  await expect(page.getByText('Count expiring words', { exact: true })).toHaveCount(0);
  await expect(page.getByText('Renamed report assistant', { exact: true })).toHaveCount(0);
  await page.unrouteAll({ behavior: 'wait' });
});
