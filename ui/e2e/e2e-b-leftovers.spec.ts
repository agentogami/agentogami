import { viewAs } from './view-as';
import { expect, test } from '@playwright/test';
import { WS, mockHost, persian, runResult, shot, shotOf, sseStream } from './e2e-b-lib';

// The last small round: the live step without a hash, the Tools tab's scaffold test in Persian, a message typed while a run
// is interrupted, and the page picker's hand-off messages in the person's language (that one is in designer-cards.spec.ts).
test.use({ viewport: { width: 1280, height: 1000 } });
const design = (run = '') => `/workspaces/${WS}/agent/design${run ? `?brain_run=${run}` : ''}`;
const tryPane = (run = '') => `/workspaces/${WS}/agent/try${run ? `?try_run=${run}` : ''}`;
const HEX = /[0-9a-f]{12}/;

const steps = (live: string) => (['describe', 'design', 'build', 'test', 'live'] as const).map(key => ({ key, state: key === 'live' ? 'verified' : 'not_started',
  summary: key === 'live' ? live : `${key} not started` }));
const tiles = ['purpose', 'knowledge', 'connections', 'actions', 'guardrails', 'model'].map(key => ({ key, state: 'not_started', summary: `${key} not started`, explanation: '', origin: 'fixture' }));
const blueprint = (live: string) => ({ source_hash: null, spec_hash: null, build_identity: null, changed_since_build: false, steps: steps(live), tiles,
  ready_count: 0, missing: [], attention_count: 0, fingerprint: `live-${live}` });

for (const language of ['en', 'fa'] as const) {
  test(`the live step names the agent and its version, never a hash (${language})`, async ({ page }) => {
  await viewAs(page, 'advanced');   // the right-hand panel and the blueprint are Advanced's since slice 3
    if (language === 'fa') await persian(page);
    await mockHost(page, { blueprint: blueprint('Your agent is live: Blue Door FAQ · Version 3.') });
    await page.goto(design());
    const live = page.locator('.blueprint-stages li').last();
    await expect(live).toBeVisible();
    await shotOf(page.locator('.blueprint-stages'), `leftover-live-step-${language}`);
    await expect(live).toContainText(language === 'en' ? 'Your agent is live: Blue Door FAQ · Version 3.' : 'دستیار شما فعال است');
    if (language === 'fa') await expect(live).toContainText('نسخهٔ ۳');
    expect((await live.innerText()).replace(/[⁦-⁩]/g, '')).not.toMatch(HEX);
  });
}

const manifest = { name: 'example', version: 1, purpose: 'Double values', side_effects: false, secret_refs: [], egress: [], dependencies: [], reads: [], writes: [], traces_to: [] };
async function toolsHost(page: import('@playwright/test').Page, tasks: unknown[]) {
  const host = await mockHost(page);
  await page.route(url => url.pathname === `/api/workspaces/${WS}/tools`, route => route.fulfill({ json: { tools: [{ name: 'example', version: 1, manifest,
    approval_hash: 'sha256:a', code: '', tests: '', tests_passed: false, approved: false, registered: false }] } }));
  await page.route(url => url.pathname === `/api/workspaces/${WS}/tools/execution-tasks`, route => route.fulfill({ json: { tasks } }));
  return host;
}

test('the scaffold test on the Tools tab is Persian (and English is exactly what it was)', async ({ page }) => {
  await persian(page);
  await toolsHost(page, [{ task_id: 'task-1', objective: 'Check the reporting tool' }]);
  await page.goto(`/workspaces/${WS}/agent/tools`);
  await expect(page.getByText('کار برای آزمایش‌های ابزار')).toBeVisible();
  await expect(page.getByRole('option', { name: 'یک کار انتخاب کنید' })).toBeAttached();
  await expect(page.getByRole('option', { name: 'Check the reporting tool' })).toBeAttached();            // the task's own words, as written
  await expect(page.getByRole('button', { name: 'اجرای آزمایش‌های محیط امن' })).toBeVisible();
  await shot(page, 'leftover-scaffold-fa');
  await expect(page.getByText(/Run sandbox tests|Choose a task|Task for scaffold tests/)).toHaveCount(0);
  const english = await page.context().newPage();
  await toolsHost(english, [{ task_id: 'task-1', objective: 'Check the reporting tool' }]);
  await english.goto(`/workspaces/${WS}/agent/tools`);
  await english.evaluate(() => localStorage.setItem('agentogami_studio_language', 'en'));
  await english.reload();
  await expect(english.getByText('Task for scaffold tests')).toBeVisible();
  await expect(english.getByRole('button', { name: 'Run sandbox tests', exact: true })).toBeVisible();
});

test('with no task the scaffold test says to create one in Design, in Persian', async ({ page }) => {
  await persian(page);
  await toolsHost(page, []);
  await page.goto(`/workspaces/${WS}/agent/tools`);
  await expect(page.getByText('پیش از اجرای این آزمایش‌های ابزار، در تب «طراحی» یک کار برای آن‌ها بسازید.')).toBeVisible();
});

for (const where of ['design', 'try'] as const) {
  test(`a message typed while the run is interrupted is sent at once and supersedes it (${where})`, async ({ page }) => {
    const host = await mockHost(page);
    host.run = runResult({ status: 'interrupted' });
    // the try-out reads the conversation of the run it opened on, so the message that replaces that turn goes to the same one
    await page.route(url => url.pathname.includes('/conversations/test/'), route => route.fulfill({ json: { source: 'test', state: { state: 'ok' },
      conversation: { session_id: `agent:${WS}`, source: 'test', truncated: false, total_turns: 1, turns: [{ run_id: 'run-1', question: 'A long answer, please',
        answer: '', at: '2026-12-20T10:00:00Z', state: 'working', sources: [], ratings: [] }] } } }));
    await page.goto(where === 'design' ? design('run-1') : tryPane('run-1'));
    await expect(page.getByRole('button', { name: 'Resume' })).toBeVisible();
    await shot(page, `leftover-interrupted-${where}-en`);
    const box = page.getByRole('textbox', { name: where === 'design' ? 'Message Brain' : 'Message your agent' });
    await box.fill('Start over with a shorter answer');
    await page.getByRole('button', { name: 'Send', exact: true }).click();
    await expect.poll(() => host.posts.length).toBe(1);
    expect(host.posts[0].body).toEqual({ input: 'Start over with a shorter answer', request_key: expect.any(String), supersede: true });
    await expect(page.getByLabel('Queued messages')).toHaveCount(0);
    await expect(page).toHaveURL(/(brain|try)_run=run-2/);
    await shot(page, `leftover-superseded-${where}-en`);
  });
}

test('a message typed while a run is working is still held until it ends: it never supersedes', async ({ page }) => {
  const host = await mockHost(page);
  host.run = runResult({ status: 'running' });
  const events = await sseStream(page);
  try {
    await page.goto(design('run-1'));
    await events.connected(1);
    await page.getByRole('textbox', { name: 'Message Brain' }).fill('One more thing');
    await page.getByRole('button', { name: 'Send', exact: true }).click();
    await expect(page.getByLabel('Queued messages')).toContainText('One more thing');
    expect(host.posts).toEqual([]);
  } finally { await events.close(); }
});
