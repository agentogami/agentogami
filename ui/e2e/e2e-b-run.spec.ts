import { viewAs } from './view-as';
import { expect, test } from '@playwright/test';
import { WS, approvalRow, mockHost, persian, runResult, shot, shotOf, sseStream } from './e2e-b-lib';

// Lane-B fixes M1-M5 on the run chrome (05.13 / 05.16): the waiting line, the approval card's words, a failed model run, an
// interrupted run. The host is mocked at the network edge; the stream is real SSE bytes. Every test names the e2e ledger id it fixes.
test.use({ viewport: { width: 1280, height: 1000 } });
const design = (run = 'run-1') => `/workspaces/${WS}/agent/design?brain_run=${run}`;
const tryPane = (run = 'run-1') => `/workspaces/${WS}/agent/try?try_run=${run}`;
const taskArgs = (goal: string) => ({ objective: goal, constraints: ['Stay small.'], done_criteria: ['It ran.'], limits: { spend: 100000, max_runs: 1 },
  execution_scope: { goal, image_digest: 'sha256:' + 'e'.repeat(64), egress_hosts: [], credential_refs: [], package_index: null, expires_at: '2037-12-31T00:00:00Z' } });

for (const language of ['en', 'fa'] as const) {
  test(`M1 (1.5a1) an open approval card makes the line say it is waiting and stops the timer (${language})`, async ({ page }) => {
    if (language === 'fa') await persian(page);
    const host = await mockHost(page);
    // The saved status can lag the card: "running" with an approval listed (the race the tester hit in 3 of 4 runs).
    host.run = runResult({ status: 'running', pending_approvals: ['ap-1'] });
    host.approvals = [approvalRow({ args: taskArgs('run the experiment abc') })];
    const events = await sseStream(page);
    try {
      await page.goto(design());
      await events.connected(1);
      const line = page.locator('p[aria-label="Run activity"]');
      await expect(page.getByRole('button', { name: language === 'en' ? 'Allow once' : 'یک‌بار اجازه بده' })).toBeVisible();
      await page.waitForTimeout(1500);
      await shot(page, `m1-waiting-${language}`);
      await expect(line).toContainText(language === 'en' ? 'Waiting for approval' : 'در انتظار تأیید شما');
      const before = (await line.innerText()).split(/[·–]/)[1];
      await page.waitForTimeout(2300);
      expect((await line.innerText()).split(/[·–]/)[1], 'the timer did not move while waiting').toBe(before);
    } finally { await events.close(); }
  });
}

test('M1 (1.5a1) the saved status is read again when the segment ends, so a run that waited stops saying "Working"', async ({ page }) => {
  const host = await mockHost(page);
  host.run = runResult({ status: 'running' });
  const events = await sseStream(page);
  try {
    await page.goto(design());
    await events.connected(1);
    const line = page.locator('p[aria-label="Run activity"]');
    await expect(line).toContainText('Working');
    events.emit('approval.requested', {}, 1);                 // the card opens; the saved status has not caught up yet
    await page.waitForTimeout(300);
    await expect(line).toContainText('Working');
    host.run = runResult({ status: 'waiting_approval' });
    events.emit('segment.ended', {}, 2);                       // the segment ends AFTER the ask: only this read sees "waiting"
    await expect(line).toContainText('Waiting for approval');
  } finally { await events.close(); }
});

for (const language of ['en', 'fa'] as const) {
  test(`M2 (1.5a2) a sandbox task approval says what is being approved, in ${language === 'en' ? 'English' : 'Persian'}`, async ({ page }) => {
    if (language === 'fa') await persian(page);
    const host = await mockHost(page);
    host.run = runResult({ status: 'waiting_approval', pending_approvals: ['ap-1'] });
    host.approvals = [approvalRow({ args: taskArgs('run the experiment abc') })];
    const events = await sseStream(page);
    try {
      await page.goto(design());
      const card = page.getByLabel(language === 'en' ? 'Approval request' : 'درخواست تأیید');
      await expect(card).toBeVisible();
      await shot(page, `m2-approval-card-${language}`);
      await expect(card.locator('h3')).toHaveText(language === 'en' ? 'Set up a task' : 'آماده‌سازی یک کار');
      await expect(card).not.toContainText('this action');
      await expect(card.getByText('run the experiment abc', { exact: true })).toBeVisible();   // the goal, as written
      await expect(card.getByText('It ran.', { exact: true })).toBeVisible();                   // what counts as done
      await expect(card).toContainText(language === 'en' ? 'Nothing outside' : 'هیچ‌چیز بیرونی');
      await card.getByRole('button', { name: language === 'en' ? 'Allow once' : 'یک‌بار اجازه بده' }).click();
      await expect(page.getByText(language === 'en' ? 'You allowed this task once.' : 'شما این کار را یک‌بار مجاز کردید.', { exact: true })).toBeVisible();
      expect(host.posts).toEqual([{ path: '/api/approvals/ap-1', body: { decision: 'approve', revision: 1 } }]);
    } finally { await events.close(); }
  });
}

test('M2 (1.5a2) a description from the host is still shown as written, and a tool with no words gets one honest line', async ({ page }) => {
  const host = await mockHost(page);
  host.run = runResult({ status: 'waiting_approval', pending_approvals: ['ap-1', 'ap-2'] });
  host.approvals = [approvalRow({ description: 'Refund order 18' }), approvalRow({ approval_id: 'ap-2', tool: 'some_new_tool', args: {} })];
  const events = await sseStream(page);
  try {
    await page.goto(design());
    await expect(page.getByRole('heading', { name: 'Refund order 18' })).toBeVisible();
    await expect(page.getByRole('heading', { name: 'An action that needs your approval' })).toBeVisible();
    await expect(page.locator('body')).not.toContainText('some_new_tool');
  } finally { await events.close(); }
});

test('M2 (1.3) run_code and create_task show their own verbs, not "Working", and never a raw tool name in Simple view', async ({ page }) => {
  const host = await mockHost(page);
  host.run = runResult({ status: 'running' });
  const events = await sseStream(page);
  try {
    await page.goto(design());
    await events.connected(1);
    events.emit('tool.started', { tool_call_id: 't1', tool: 'run_code', preview: 'import time' });
    const line = page.locator('p[aria-label="Run activity"]');
    await expect(page.locator('.run-activity-details')).toBeVisible();
    await page.waitForTimeout(500);
    await shot(page, 'm2-tool-verbs-en');
    await expect(line).toContainText('Running a script in the sandbox');
    events.emit('tool.completed', { tool_call_id: 't1', tool: 'run_code', error: false, duration: 3, preview: 'done' });
    events.emit('tool.started', { tool_call_id: 't2', tool: 'create_task', preview: '{}' });
    await expect(line).toContainText('Setting up a task');
    events.emit('tool.completed', { tool_call_id: 't2', tool: 'create_task', error: false, duration: 1, preview: 'ok' });
    await page.locator('.run-activity-details summary').click();
    await expect(page.getByLabel('Tool activity')).toContainText('Ran a script in the sandbox');
    await expect(page.getByLabel('Tool activity')).toContainText('Set up a task');
    await expect(page.locator('.run-activity-details')).not.toContainText(/run_code|create_task/);
  } finally { await events.close(); }
});

for (const capability of ['tasks', 'exec']) {
  test(`M2 (2.4) Switch to Work names what the request needs in plain words, not "${capability}"`, async ({ page }) => {
    const host = await mockHost(page);
    host.run = runResult({ status: 'completed', output: { required_capability: capability },
      original_request: { run_id: 'run-1', session_id: `brain:${WS}`, mode: 'chat', input: 'Please run it', attachment_refs: [] } });
    await page.goto(design());
    const offer = page.locator('[aria-label="Work needed"]');
    await expect(offer.getByRole('button', { name: 'Switch to Work and run' })).toBeVisible();
    await shotOf(offer, `m2-switch-to-work-${capability}`);
    await expect(offer).toContainText(capability === 'tasks' ? 'This request needs to run a task, which only Work mode can do.' : 'This request needs to run code in a safe sandbox, which only Work mode can do.');
    await expect(offer).not.toContainText(new RegExp(`needs ${capability}\\b`));
  });
}

test('M3 (7.3a) a wrong or expired token says to sign in, and the button opens the Sign in dialog (Home and Inbox)', async ({ page }) => {
  await page.addInitScript(() => localStorage.setItem('agentogami_token', 'expired-token'));   // a sign-in that was there and stopped working (a visitor who never signed in is welcomed instead: e2e/signed-out-welcome.spec.ts)
  await mockHost(page);
  await page.route(url => url.pathname === '/api/home' || url.pathname === '/api/inbox', route => route.fulfill({ status: 401, json: { detail: 'unauthorized' } }));
  await page.goto('/');
  await expect(page.getByRole('heading', { name: 'Agents unavailable' })).toBeVisible();
  await shot(page, 'm3-home-signin-en');
  await expect(page.getByText(/Your sign-in is missing or has expired/)).toBeVisible();
  await page.getByRole('main').getByRole('button', { name: 'Sign in' }).click();
  await expect(page.getByRole('dialog').getByLabel('Token')).toBeVisible();
  await page.keyboard.press('Escape');
  await page.goto('/inbox');
  await expect(page.getByRole('heading', { name: 'Inbox is unavailable' })).toBeVisible();
  await shot(page, 'm3-inbox-signin-en');
  await expect(page.getByText(/Your sign-in is missing or has expired/)).toBeVisible();
});

test('M3 (7.2a) any other failure keeps its own wording: a 500 is not a sign-in problem', async ({ page }) => {
  await mockHost(page);
  await page.route(url => url.pathname === '/api/home', route => route.fulfill({ status: 500, json: { detail: 'boom' } }));
  await page.goto('/');
  await expect(page.getByRole('heading', { name: 'Agents unavailable' })).toBeVisible();
  await expect(page.getByText('Try loading your agents again.')).toBeVisible();
  await expect(page.getByText(/sign-in/i)).toHaveCount(0);
});

test('M4 (7.1a) a failed model run says why and what to do, and "send the same message again" is one new turn', async ({ page }) => {
  const host = await mockHost(page);
  host.run = runResult({ status: 'failed' });
  host.transcript = { session_id: `brain:${WS}`, latest_run_id: 'run-1', messages: [
    { role: 'user', parts: [{ kind: 'text', id: 'run-1:u1', text: 'Hello while the model is down' }] }] };
  await page.goto(design());
  const card = page.getByLabel('Designer response');
  await expect(card).toContainText('Failed');
  await shot(page, 'm4-failed-en');
  await expect(card).toContainText('The AI service may be unavailable');
  await expect(card).toContainText('Try again in a moment. Your message is kept.');
  await card.getByRole('button', { name: 'Send the same message again' }).click();
  await expect.poll(() => host.posts.length).toBe(1);
  expect(host.posts[0].body).toEqual({ input: 'Hello while the model is down', request_key: expect.any(String) });
  expect(decodeURIComponent(host.posts[0].path)).toBe(`/api/sessions/brain:${WS}/runs`);
});

test('M4 (7.1a) a failure the page saw as a model-service class is named as the AI service, in Persian too', async ({ page }) => {
  await persian(page);
  const host = await mockHost(page);
  host.run = runResult({ status: 'running' });
  const events = await sseStream(page);
  try {
    await page.goto(design());
    await events.connected(1);
    host.run = runResult({ status: 'failed' });
    events.emit('run.failed', { generation: 1, segment_id: 's1', error: 'Transient' }, 1);
    const card = page.getByLabel('Designer response');
    await expect(card).toContainText(/Failed|ناموفق/);
    await page.waitForTimeout(500);
    await shot(page, 'm4-failed-fa');
    await expect(card).toContainText('سرویس هوش مصنوعی در دسترس نیست یا پاسخ نداد');
  } finally { await events.close(); }
});

// Owner bug 2026-11-02: the brain read the page choices twice for a question-card answer and the turn failed; Studio said the AI
// service was down. A stuck turn (`UnexpectedModelBehavior`: a tool's or the output's retries spent) is said as stuck, in both languages.
for (const lang of ['en', 'fa'] as const) {
  test(`M4 a turn the brain got stuck in is not blamed on the AI service (${lang})`, async ({ page }) => {
    if (lang === 'fa') await persian(page);
    const host = await mockHost(page);
    host.run = runResult({ status: 'running' });
    const events = await sseStream(page);
    try {
      await page.goto(design());
      await events.connected(1);
      host.run = runResult({ status: 'failed' });
      events.emit('run.failed', { generation: 1, segment_id: 's1', error: 'UnexpectedModelBehavior' }, 1);
      const card = page.getByLabel('Designer response');
      await expect(card).toContainText(/Failed|ناموفق/);
      await page.waitForTimeout(500);
      await shot(page, `m4-stuck-${lang}`);
      if (lang === 'en') {
        await expect(card).toContainText('The AI got stuck on this step and stopped, so this turn could not finish.');
        await expect(card).toContainText('Try again, or say it differently. Your message is kept.');
        await expect(card).not.toContainText('AI service');
      } else {
        await expect(card).toContainText('هوش مصنوعی در این مرحله گیر کرد و متوقف شد');
        await expect(card).toContainText('دوباره تلاش کنید یا حرفتان را به شکل دیگری بگویید');
        await expect(card).not.toContainText('سرویس هوش مصنوعی');
      }
    } finally { await events.close(); }
  });
}

//  (Issue #149): the provider refused the workspace's account or key (HTTP 401 or 403). "Try again in a moment" was
// misleading; the page says the provider did not accept it and that retrying will not help, whether it saw the event or opened later.
for (const seen of ['event', 'result'] as const) {
  test(`M4 a refused account or key is not "try again in a moment" (${seen})`, async ({ page }) => {
    const host = await mockHost(page);
    host.run = runResult(seen === 'event' ? { status: 'running' } : { status: 'failed', failure_reason: 'provider_auth' });
    const events = await sseStream(page);
    try {
      await page.goto(design());
      if (seen === 'event') {
        await events.connected(1);
        host.run = runResult({ status: 'failed', failure_reason: 'provider_auth' });
        events.emit('run.failed', { generation: 1, segment_id: 's1', error: 'Fatal', reason: 'provider_auth' }, 1);
      }
      const card = page.getByLabel('Designer response');
      await expect(card).toContainText("The AI provider did not accept this workspace's account or key, so this turn could not finish.");
      await expect(card).toContainText("Retrying will not help until the workspace's administrator checks the AI provider account.");
      await expect(card).not.toContainText('Try again in a moment');
      await page.waitForTimeout(500);
      await shot(page, `m4-account-${seen}`);
    } finally { await events.close(); }
  });
}

// First install 2026-12-21: on a self-hosted server with no model key, the owner was told retrying will not help "until the workspace's
// administrator checks the AI provider account": they are that administrator. The owner reads where the server's key goes (the .env
// variable and docker compose up -d); the operator also gets Studio's Models and keys page, where it is set with no restart.
for (const who of ['owner', 'operator'] as const) {
  for (const language of ['en', 'fa'] as const) {
    test(`M4 a refused key on a self-hosted server tells its ${who} where the server's key goes (${language})`, async ({ page }) => {
      if (language === 'fa') await persian(page);
      const host = await mockHost(page, { operator: who === 'operator',
        providers: { deployment_mode: 'self_hosted', managed_ready: true, providers: [], server_keys: [{ variable: 'OPENROUTER_API_KEY', set: false }] } });
      host.run = runResult({ status: 'failed', failure_reason: 'provider_auth' });
      await page.goto(design());
      const card = page.getByLabel('Designer response');
      await expect(card).toContainText('OPENROUTER_API_KEY');
      await expect(card).toContainText('docker compose up -d');
      const link = card.getByRole('link', { name: language === 'en' ? 'Open Models and keys' : 'باز کردن مدل‌ها و کلیدها' });
      if (who === 'operator') {
        await expect(link).toHaveAttribute('href', '/admin/models');
        if (language === 'en') await expect(card).toContainText('Set it in Operator → Models and keys (no restart)');
      } else {
        await expect(link).toHaveCount(0);
        if (language === 'en') await expect(card).toContainText('Put your key in .env as OPENROUTER_API_KEY, run docker compose up -d');
      }
      if (language === 'en') await expect(card).not.toContainText("workspace's administrator");
      await page.waitForTimeout(300);
      await shot(page, `m4-account-self-${who}-${language}`);
    });
  }
}

test('M4 the attack: on Cloud a refused key keeps the administrator line and names no server variable', async ({ page }) => {
  const host = await mockHost(page, { operator: true,
    providers: { deployment_mode: 'cloud', managed_ready: true, providers: [], server_keys: [{ variable: 'OPENROUTER_API_KEY', set: false }] } });
  host.run = runResult({ status: 'failed', failure_reason: 'provider_auth' });
  await page.goto(design());
  const card = page.getByLabel('Designer response');
  await expect(card).toContainText("Retrying will not help until the workspace's administrator checks the AI provider account.");
  await expect(card).not.toContainText('OPENROUTER_API_KEY');
  await expect(card.getByRole('link', { name: 'Open Models and keys' })).toHaveCount(0);
});

for (const where of ['design', 'try'] as const) {
  test(`M5 (7.6a) an interrupted run offers Resume, drops Stop and the spinner, and Resume continues the same run (${where})`, async ({ page }) => {
    const host = await mockHost(page);
    host.run = runResult({ status: 'interrupted' });
    await page.goto(where === 'design' ? design() : tryPane());
    const card = page.getByLabel(where === 'design' ? 'Designer response' : 'Agent response');
    await expect(card).toContainText("Interrupted: resume, or send new input");
    await page.waitForTimeout(500);
    await shot(page, `m5-interrupted-${where}-en`);
    await expect(card.getByRole('button', { name: 'Resume' })).toBeVisible();
    await expect(page.getByRole('button', { name: 'Stop', exact: true })).toHaveCount(0);
    await expect(page.getByText('Working on your agent')).toHaveCount(0);   // the blueprint's spinner
    await expect(page.locator('p[aria-label="Run activity"]')).toHaveCount(0);
    await card.getByRole('button', { name: 'Resume' }).click();
    await expect(page.getByText('Resumed and finished.')).toBeVisible();
    expect(host.resumes).toBe(1);
  });
}

test('M5 (7.6a) a working run still shows Stop and the spinner (only an interrupted run drops them)', async ({ page }) => {
  await viewAs(page, 'advanced');   // the right-hand panel and the blueprint are Advanced's since slice 3
  const host = await mockHost(page);
  host.run = runResult({ status: 'running' });
  const events = await sseStream(page);
  try {
    await page.goto(design());
    await events.connected(1);
    await expect(page.getByRole('button', { name: 'Stop', exact: true })).toBeVisible();
    await expect(page.getByText('Working on your agent')).toBeVisible();
  } finally { await events.close(); }
});

test('M5 a Resume the host refuses says so and can be tried again', async ({ page }) => {
  const host = await mockHost(page);
  host.run = runResult({ status: 'interrupted' });
  await page.route(url => /\/resume$/.test(url.pathname), route => route.fulfill({ status: 409, json: { error: 'busy' } }));
  await page.goto(design());
  await page.getByRole('button', { name: 'Resume' }).click();
  await expect(page.getByText('The run could not be resumed. Try again.')).toBeVisible();
  await expect(page.getByRole('button', { name: 'Resume' })).toBeEnabled();
});
