import { expect, test } from '@playwright/test';

test('embedded terminal questions retain controls without duplicate conversation chrome', async ({ page }) => {
  await page.route('**/api/runs/**', route => route.fulfill({ json: {
    run_id: 'embedded-source', session_id: 'embedded-session', mode: 'chat', answerable: true,
    status: 'completed', output: { questions: [{ question: 'Where?', choices: ['Here'], multi_select: false }] },
    partial: null, continuation_run_id: null,
  } }));
  await page.goto('/e2e/questions.html?run=embedded-source&embedded=1');
  await expect(page.getByRole('button', { name: 'Here', exact: true })).toBeVisible();
  await expect(page.getByLabel('Something else', { exact: true })).toBeVisible();
  await expect(page.getByRole('heading', { name: 'Your agent', exact: true })).toHaveCount(0);
  await expect(page.getByRole('status')).toHaveCount(0);
});

test('test_clarify_choices_shown_and_click_sent_as_next_message', async ({ page }) => {
  const submissions: { path: string; body: Record<string, unknown> }[] = [];
  await page.route('**/v1/**', route => route.fulfill({ json: { pending: [], messages: [], workspaces: [] } }));
  await page.route(/\/api\/(runs|sessions)\//, async route => {
    const request = route.request();
    const path = new URL(request.url()).pathname;
    if (request.method() === 'POST') {
      submissions.push({ path, body: request.postDataJSON() });
      return route.fulfill({ status: 202, json: { run_id: 'next-run' } });
    }
    if (path === '/api/runs/next-run') return route.fulfill({ json: {
      run_id: 'next-run', status: 'completed', output: 'Here is your short report.', partial: null,
      limit_reason: null, unresolved_operations: [],
    } });
    return route.fulfill({ json: {
      run_id: 'question-run', session_id: 'private-session', mode: 'chat', answerable: true, status: 'completed',
      output: { questions: [{ question: 'Which format?', choices: ['A short report', 'A detailed report'], multi_select: false }] },
      usage: {}, budget: {}, pending_approvals: [], error: null, partial: null,
    } });
  });
  await page.goto('/e2e/questions.html?run=question-run');
  const choice = page.getByRole('button', { name: 'A short report (Recommended)', exact: true });
  await expect(choice).toBeVisible();
  await choice.dblclick();
  await expect.poll(() => submissions.length).toBe(1);
  expect(submissions[0].path).toBe('/api/sessions/private-session/runs');
  expect(submissions[0].body.input).toBe('A short report');
  expect(submissions[0].body.request_key).toEqual(expect.any(String));
  expect(submissions[0].body.mode).toBe('chat');
  expect(Object.keys(submissions[0].body).sort()).toEqual(['input', 'mode', 'request_key']);
});

test('terminal question group collects multi-select and free answers into one exact message', async ({ page }, info) => {
  await page.setViewportSize({ width: 390, height: 844 });
  await page.emulateMedia({ reducedMotion: 'reduce' });
  const submissions: Record<string, unknown>[] = [];
  const output = { questions: [
    { question: '**What should the report include?** <script>window.questionOwned=true</script>',
      choices: ['Email (Recommended)', 'Notes', 'A chart'], multi_select: true },
    { question: 'Where should it go?', choices: null, multi_select: false },
  ] };
  await page.route(/\/api\/(runs|sessions)\//, async route => {
    const request = route.request();
    const path = new URL(request.url()).pathname;
    if (request.method() === 'POST') {
      submissions.push(request.postDataJSON());
      return route.fulfill({ status: 202, json: { run_id: 'group-next' } });
    }
    return route.fulfill({ json: path.endsWith('/group-next')
      ? { status: 'completed', output: 'Ready.', partial: null, limit_reason: null }
      : { run_id: 'group-source', session_id: 'private-session', mode: 'chat', answerable: true,
        status: 'completed', output, partial: null } });
  });
  await page.goto('/e2e/questions.html?run=group-source&session_id=forged&mode=work');
  await page.getByRole('button', { name: 'Email (Recommended)', exact: true }).click();
  await page.getByRole('button', { name: 'Notes', exact: true }).click();
  expect(submissions).toEqual([]);
  await page.getByLabel('Something else — question 1').fill('Add attachments');
  await expect(page.getByRole('button', { name: 'Send answer', exact: true })).toBeDisabled();
  await page.getByLabel('Something else — question 2').fill('Use the staging folder');
  await expect(page.getByRole('button', { name: 'Send answer', exact: true })).toBeEnabled();
  expect(await page.evaluate(() => 'questionOwned' in window)).toBe(false);
  await expect(page.locator('script').filter({ hasText: 'window.questionOwned' })).toHaveCount(0);
  for (const theme of ['light', 'dark']) {
    await page.locator('html').evaluate((element, value) => element.setAttribute('data-theme', value), theme);
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
    await page.screenshot({ path: info.outputPath('question-phone-' + theme + '.png'), fullPage: true });
  }
  await page.getByRole('button', { name: 'Send answer', exact: true }).click();
  await expect.poll(() => submissions.length).toBe(1);
  expect(submissions[0]).toEqual({ input: 'Email, Notes, Add attachments\nUse the staging folder',
    request_key: 'question:group-source', mode: 'chat' });
});

test('terminal question retry keeps the exact answer and key while a new run is working', async ({ page }) => {
  const posts: Record<string, unknown>[] = [];
  let finish = false;
  await page.route('**/v1/**', route => route.fulfill({ json: { pending: [], agents: [], workspaces: [], choices: [] } }));
  await page.route(/\/api\/(runs|sessions)\//, async route => {
    const request = route.request();
    const path = new URL(request.url()).pathname;
    if (request.method() === 'POST') {
      posts.push(request.postDataJSON());
      return posts.length === 1 ? route.fulfill({ status: 503, json: { error: 'unavailable' } })
        : route.fulfill({ status: 202, json: { run_id: 'retry-next' } });
    }
    return route.fulfill({ json: path.endsWith('/retry-next')
      ? { status: finish ? 'completed' : 'admitted', output: finish ? 'Done with your answer.' : null, partial: null }
      : { run_id: 'retry-source', session_id: 'original-session', mode: 'chat', answerable: true, status: 'completed',
        output: { questions: [{ question: 'Where?', choices: ['Staging', 'Production'], multi_select: false }] }, partial: null } });
  });
  await page.goto('/e2e/questions.html?run=retry-source');
  const free = page.getByLabel('Something else', { exact: true });
  await free.fill('Use my own folder');
  await free.press('Enter');
  await expect(page.getByRole('alert')).toContainText('Answer not confirmed');
  await expect(page.getByRole('button', { name: 'Staging (Recommended)', exact: true })).toBeDisabled();
  await page.getByRole('button', { name: 'Retry answer', exact: true }).click();
  await expect(page.getByRole('status').filter({ hasText: 'Working' })).toBeVisible();
  await expect(page).toHaveURL(/run=retry-next/);
  await expect(page.getByText('Saved', { exact: true })).toHaveCount(0);
  expect(posts).toEqual([
    { input: 'Use my own folder', request_key: 'question:retry-source', mode: 'chat' },
    { input: 'Use my own folder', request_key: 'question:retry-source', mode: 'chat' },
  ]);
  finish = true;
  await expect(page.getByText('Done with your answer.', { exact: true })).toBeVisible();
  await expect(page.getByText('Saved', { exact: true })).toBeVisible();
  await page.reload();
  await expect(page.getByText('Done with your answer.', { exact: true })).toBeVisible();
  expect(posts).toHaveLength(2);
});

test('an unavailable inbox read is said plainly, with no false pending count and no retired question read', async ({ page }) => {
  const legacyQuestions: string[] = [];
  await page.route('**/v1/**', route => {
    const path = new URL(route.request().url()).pathname;
    if (path.includes('/questions')) legacyQuestions.push(path);
    return route.fulfill({ json: { pending: [], agents: [], workspaces: [], choices: [] } });
  });
  await page.route('**/api/inbox', route => route.fulfill({ status: 503, json: { error: 'unavailable' } }));
  await page.route('**/api/home', route => route.fulfill({ json: { agents: [] } }));
  await page.goto('/');
  const link = page.getByRole('navigation', { name: 'Main navigation' }).getByRole('link', { name: 'Inbox, unavailable', exact: true });
  await expect(link).toBeVisible();
  await expect(link.getByText(/^\d+$/)).toHaveCount(0);
  await link.click();
  await expect(page.getByRole('alert')).toContainText('Inbox is unavailable');
  expect(legacyQuestions).toEqual([]);
});
