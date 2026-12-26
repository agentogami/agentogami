import { test, expect, type Page } from '@playwright/test';
import { installDesignReads } from './api-fixtures';
import { runResult, sseStream } from './e2e-b-lib';

// the person's background tasks in Studio, with the host mocked at the network edge. The ownership, cancellation and
// refusal guarantees are tests/hosts/test_task_control_routes.py; this checks what the person sees and what the page sends.
const STUDIO = '/e2e/markdown.html?path=/workspaces/test-workspace/studio';
// `can_resume` is the host's word that Resume can work (its allowance is not used up); a paused task has it unless a test says otherwise.
const task = (id: string, objective: string, state: string, revision = 1, waiting_reason: string | null = null, can_resume = state === 'paused') =>
  ({ task_id: id, objective, state, waiting_reason, revision, started_at: '2026-10-28T08:00:00+00:00', deadline: '2026-10-29T08:00:00+00:00', can_resume });

async function install(page: Page, initial: unknown[]) {
  await installDesignReads(page, 'test-workspace');
  const state = { tasks: initial, canControl: true, lists: 0, changes: [] as { path: string; body: unknown }[] };
  let release: (() => void) | undefined;
  let reply: { status: number; json: unknown } = { status: 200, json: { task_id: 't', state: 'paused', waiting_reason: null, revision: 2 } };
  await page.route(url => url.pathname === '/api/tasks', route => { state.lists++; return route.fulfill({ json: { tasks: state.tasks, can_control: state.canControl } }); });
  await page.route(url => /^\/api\/tasks\/[^/]+\/state$/.test(url.pathname), async route => {
    state.changes.push({ path: new URL(route.request().url()).pathname, body: route.request().postDataJSON() });
    if (release === undefined && hold) await new Promise<void>(resolve => { release = resolve; });
    return route.fulfill(reply);
  });
  let hold = false;
  return {
    state,
    holdReplies: () => { hold = true; },
    letThrough: () => { release?.(); hold = false; release = undefined; },
    answer: (status: number, json: unknown) => { reply = { status, json }; },
  };
}

const section = (page: Page) => page.getByRole('region', { name: 'Background tasks' });

test('the section is hidden when the person has no background tasks', async ({ page }) => {
  const host = await install(page, []);
  const listed = page.waitForResponse(response => new URL(response.url()).pathname === '/api/tasks');
  await page.goto(STUDIO);
  await listed;
  await expect(page.getByRole('textbox', { name: 'Message Brain' })).toBeVisible();
  await expect(section(page)).toHaveCount(0);
  expect(host.state.changes).toEqual([]);
});

test('each task shows its objective, its state and the buttons that state allows', async ({ page }) => {
  await install(page, [task('t-run', 'Prepare the quarterly report', 'active'), task('t-wait', 'سفارش‌های هفته را بررسی کن', 'waiting', 2, 'input'),
    task('t-pause', 'Clean the price list', 'paused', 3, 'paused by the person'), task('t-open', 'Draft the welcome email', 'open', 0)]);
  await page.goto(STUDIO);
  const rows = section(page).getByRole('listitem');
  await expect(rows).toHaveCount(4);
  const running = rows.filter({ hasText: 'Prepare the quarterly report' });
  await expect(running.getByText('Running', { exact: true })).toBeVisible();
  await expect(running.getByRole('button', { name: /^Pause/ })).toBeEnabled();
  await expect(running.getByRole('button', { name: /^Stop/ })).toBeEnabled();
  await expect(running.getByRole('button', { name: /^Resume/ })).toHaveCount(0);
  const waiting = rows.filter({ hasText: 'سفارش‌های هفته را بررسی کن' });
  await expect(waiting.getByText('Waiting', { exact: true })).toBeVisible();
  await expect(waiting.getByRole('button', { name: /^Pause/ })).toBeVisible();
  await expect(waiting.getByRole('button', { name: /^Stop/ })).toBeVisible();
  // The client's own words are shown as they were written, in their own direction.
  await expect(waiting.getByText('سفارش‌های هفته را بررسی کن')).toHaveAttribute('dir', 'auto');
  const paused = rows.filter({ hasText: 'Clean the price list' });
  await expect(paused.getByText('Paused', { exact: true })).toBeVisible();
  await expect(paused.getByRole('button', { name: /^Resume/ })).toBeVisible();
  await expect(paused.getByRole('button', { name: /^Stop/ })).toBeVisible();
  await expect(paused.getByRole('button', { name: /^Pause/ })).toHaveCount(0);
  await expect(paused).toContainText('Resuming starts a new run of this task.');   // a run of the task's allowance
  await expect(running).not.toContainText('Resuming starts a new run');
  await expect(rows.filter({ hasText: 'Draft the welcome email' }).getByText('Waiting', { exact: true })).toBeVisible();
});

test('Pause sends one request with the revision the person was looking at, then refreshes the list', async ({ page }) => {
  const host = await install(page, [task('t-run', 'Prepare the quarterly report', 'active', 4)]);
  await page.goto(STUDIO);
  const row = section(page).getByRole('listitem');
  await expect(row).toHaveCount(1);
  const before = host.state.lists;
  host.state.tasks = [task('t-run', 'Prepare the quarterly report', 'paused', 5, 'paused by the person')];
  await row.getByRole('button', { name: /^Pause/ }).click();
  await expect(row.getByText('Paused', { exact: true })).toBeVisible();
  expect(host.state.changes).toEqual([{ path: '/api/tasks/t-run/state', body: { state: 'paused', expected_revision: 4 } }]);
  expect(host.state.lists).toBeGreaterThan(before);
  // The host's Resume writes a continuation of the task and starts it, so the task is running again and still listed, one revision on.
  host.state.tasks = [task('t-run', 'Prepare the quarterly report', 'active', 6)];
  await row.getByRole('button', { name: /^Resume/ }).click();
  await expect.poll(() => host.state.changes.length).toBe(2);
  expect(host.state.changes[1]).toEqual({ path: '/api/tasks/t-run/state', body: { state: 'active', expected_revision: 5 } });
  await expect(row.getByText('Running', { exact: true })).toBeVisible();
  await expect(row.getByRole('button', { name: /^Pause/ })).toBeEnabled();
});

test('Stop asks first, says what it does, sends nothing on Cancel and stopped on Confirm', async ({ page }) => {
  const host = await install(page, [task('t-run', 'Prepare the quarterly report', 'active', 4)]);
  await page.goto(STUDIO);
  const row = section(page).getByRole('listitem');
  await row.getByRole('button', { name: /^Stop/ }).click();
  const dialog = page.getByRole('dialog', { name: 'Are you sure you want to stop this task?' });
  await expect(dialog).toBeVisible();
  await expect(dialog).toContainText('Prepare the quarterly report');
  await expect(dialog).toContainText("it can't be resumed");
  await expect(dialog).toContainText('stays done');
  await dialog.getByRole('button', { name: 'Cancel' }).click();
  await expect(dialog).toBeHidden();
  expect(host.state.changes).toEqual([]);
  host.state.tasks = [];
  await row.getByRole('button', { name: /^Stop/ }).click();
  await dialog.getByRole('button', { name: 'Stop task' }).click();
  await expect(section(page)).toHaveCount(0);   // the refreshed list has nothing left to show
  expect(host.state.changes).toEqual([{ path: '/api/tasks/t-run/state', body: { state: 'stopped', expected_revision: 4 } }]);
});

test('the buttons are disabled while a request is pending, so a second click sends nothing more', async ({ page }) => {
  const host = await install(page, [task('t-a', 'Prepare the quarterly report', 'active'), task('t-b', 'Clean the price list', 'paused', 3)]);
  await page.goto(STUDIO);
  const rows = section(page).getByRole('listitem');
  await expect(rows).toHaveCount(2);
  host.holdReplies();
  await rows.filter({ hasText: 'Prepare the quarterly report' }).getByRole('button', { name: /^Pause/ }).click();
  await expect.poll(() => host.state.changes.length).toBe(1);
  const buttons = section(page).getByRole('button');
  for (const button of await buttons.all()) await expect(button).toBeDisabled();
  await rows.filter({ hasText: 'Prepare the quarterly report' }).getByRole('button', { name: /^Pause/ }).click({ force: true });
  expect(host.state.changes).toHaveLength(1);
  host.letThrough();
  await expect(rows.filter({ hasText: 'Clean the price list' }).getByRole('button', { name: /^Resume/ })).toBeEnabled();
  expect(host.state.changes).toHaveLength(1);
});

test('a refused change shows the host\'s sentence, changes nothing on the page and re-reads the list', async ({ page }) => {
  const host = await install(page, [task('t-run', 'Prepare the quarterly report', 'active', 4)]);
  host.answer(409, { detail: 'This task changed since you last looked. The list has been refreshed; try again.', reason: 'stale' });
  await page.goto(STUDIO);
  const row = section(page).getByRole('listitem');
  const before = host.state.lists;
  host.state.tasks = [task('t-run', 'Prepare the quarterly report', 'active', 6)];
  await row.getByRole('button', { name: /^Pause/ }).click();
  await expect(page.getByRole('alert').filter({ hasText: 'This task changed since you last looked' })).toBeVisible();
  await expect(row.getByRole('button', { name: /^Pause/ })).toBeEnabled();
  expect(host.state.lists).toBeGreaterThan(before);
  // The next change carries the revision that was just read, not the stale one.
  host.answer(200, { task_id: 't-run', state: 'paused', waiting_reason: null, revision: 7 });
  await row.getByRole('button', { name: /^Pause/ }).click();
  await expect.poll(() => host.state.changes.length).toBe(2);
  expect(host.state.changes[1].body).toEqual({ state: 'paused', expected_revision: 6 });
  await expect(page.getByRole('alert').filter({ hasText: 'This task changed since you last looked' })).toHaveCount(0);
});

test('a host that cannot be reached is said plainly', async ({ page }) => {
  const host = await install(page, [task('t-run', 'Prepare the quarterly report', 'active', 4)]);
  host.answer(500, {});
  await page.goto(STUDIO);
  await section(page).getByRole('button', { name: /^Pause/ }).click();
  await expect(section(page).getByRole('alert')).toHaveText('This task was not changed. Try again.');
});

test('the list is read again on an interval while shown, and no longer after Studio goes away', async ({ page }) => {
  await page.clock.install();
  const host = await install(page, [task('t-run', 'Prepare the quarterly report', 'active', 4)]);
  await page.goto('/e2e/markdown.html?path=/workspaces/test-workspace/studio-remount');
  const row = section(page).getByRole('listitem');
  await expect(row).toHaveCount(1);
  host.state.tasks = [task('t-run', 'Prepare the quarterly report', 'active', 4), task('t-new', 'Clean the price list', 'active', 0)];
  await page.clock.fastForward(30_000);
  await expect(row).toHaveCount(2);
  await page.getByRole('button', { name: 'Hide Studio' }).click();
  await expect(section(page)).toHaveCount(0);
  const seen = host.state.lists;
  await page.clock.fastForward(120_000);
  await page.waitForTimeout(250);
  expect(host.state.lists).toBe(seen);
});

/** The clock moves on past the list's interval several times, with room for each answer to come in. */
async function later(page: Page) {
  for (let turn = 0; turn < 4; turn++) { await page.clock.fastForward(11_000); await page.waitForTimeout(150); }
}

for (const canControl of [false, true]) test(`an empty list is not asked for again while nothing goes on (the token ${canControl ? 'may' : 'may not'} change tasks)`, async ({ page }) => {
  await page.clock.install();
  const host = await install(page, []);
  host.state.canControl = canControl;
  await page.goto(STUDIO);
  await expect(page.getByRole('textbox', { name: 'Message Brain' })).toBeVisible();
  await expect.poll(() => host.state.lists).toBeGreaterThan(0);
  await later(page);
  const settled = host.state.lists;
  await later(page);
  expect(host.state.lists).toBe(settled);
});

test('an empty list is followed while a self-test runs, for a token that may change tasks, and read once more when the test ends', async ({ page }) => {
  await page.clock.install();
  const host = await install(page, []);
  let testing = true;
  await page.route(url => url.pathname === '/api/workspaces/test-workspace/next', route => route.fulfill({ json: { workspace_id: 'test-workspace', open_cards: [],
    ...(testing ? { built: { version: 1, clicked: false, test: { state: 'running' }, self_test: { done: 1, total: 10 } } } : {}) } }));
  await page.goto(STUDIO);
  await expect(page.getByRole('textbox', { name: 'Message Brain' })).toBeVisible();
  await later(page);
  const running = host.state.lists;
  await later(page);
  expect(host.state.lists, 'the list is followed while the test runs').toBeGreaterThan(running);
  // the test ends, and with it the task it was: what is left is read once, and then nothing more
  host.state.tasks = [task('t-done', 'Draft the welcome email', 'stopped', 2)];
  testing = false;
  await later(page);
  await expect(section(page).getByRole('listitem')).toHaveCount(1);
});

/** The conversation's newest turn is `run-1`, whose saved status is what `now` says; the reads of that status are counted. */
async function oneTurn(page: Page, now: () => string) {
  const read = { results: 0 };
  await page.route(url => url.pathname === '/api/workspaces/test-workspace/brain/transcript', route => route.fulfill({ json: {
    session_id: 'brain:test-workspace', latest_run_id: 'run-1', messages: [{ id: 'run-1:0:0', role: 'user', parts: [{ kind: 'text', id: 'run-1:0:0', text: 'Hello' }] }] } }));
  await page.route(url => url.pathname === '/api/workspaces/test-workspace/brain/runs/run-1', route => {
    read.results++;
    return route.fulfill({ json: runResult({ status: now(), output: now() === 'completed' ? 'Done.' : null }) });
  });
  return read;
}

test('a turn that was already over when the page opened asks for the list once, not once more when the page learns it ended', async ({ page }) => {
  const host = await install(page, []);
  const read = await oneTurn(page, () => 'completed');
  await page.goto(STUDIO);
  await expect.poll(() => read.results).toBeGreaterThan(0);
  await page.waitForTimeout(1500);
  expect(host.state.lists).toBe(1);
});

test('a turn that runs asks for the list once when the page sees it run and once when it ends', async ({ page }) => {
  const host = await install(page, []);
  host.state.canControl = false;
  let status = 'running';
  await oneTurn(page, () => status);
  const events = await sseStream(page);
  try {
    await page.goto(STUDIO);
    await events.connected(1);
    await expect.poll(() => host.state.lists).toBe(2);   // at load, and when the turn is seen to run
    await page.waitForTimeout(500);
    expect(host.state.lists).toBe(2);
    status = 'completed';
    events.emit('run.completed', {}, 1);
    await expect.poll(() => host.state.lists).toBe(3);
    await page.waitForTimeout(500);
    expect(host.state.lists).toBe(3);
  } finally { await events.close(); }
});

const ranOut = (id: string, objective: string, revision = 1) => task(id, objective, 'paused', revision, 'limits', false);

test('a paused task whose allowance ran out says why and offers only Stop, never a Resume that cannot work', async ({ page }) => {
  const host = await install(page, [ranOut('t-done', 'Clean the price list', 3), task('t-ok', 'Draft the welcome email', 'paused', 2, 'paused by the person')]);
  await page.goto(STUDIO);
  const rows = section(page).getByRole('listitem');
  const over = rows.filter({ hasText: 'Clean the price list' });
  await expect(over.getByText('Paused', { exact: true })).toBeVisible();
  await expect(over).toContainText('Its time or allowance ran out');
  await expect(over.getByRole('button', { name: /^Resume/ })).toHaveCount(0);
  await expect(over.getByRole('button', { name: /^Stop/ })).toBeVisible();
  await expect(over).not.toContainText('Resuming starts a new run');
  const fine = rows.filter({ hasText: 'Draft the welcome email' });
  await expect(fine.getByRole('button', { name: /^Resume/ })).toBeVisible();
  await expect(fine).not.toContainText('ran out');
  await expect(page.getByRole('button', { name: 'Stop all that ran out' })).toHaveCount(0);   // only one ran out
  expect(host.state.changes).toEqual([]);
});

test('Stop all that ran out asks once, then stops each one in turn with its own revision, and refreshes', async ({ page }) => {
  const host = await install(page, [ranOut('t-a', 'Clean the price list', 3), ranOut('t-b', 'Draft the welcome email', 7), ranOut('t-c', 'Sort the returns', 1),
    task('t-ok', 'Prepare the quarterly report', 'paused', 2, 'paused by the person'), task('t-run', 'Answer the inbox', 'active', 4)]);
  await page.goto(STUDIO);
  const all = page.getByRole('button', { name: 'Stop all that ran out' });
  await expect(all).toBeVisible();
  await all.click();
  const dialog = page.getByRole('dialog', { name: 'Stop all 3 tasks that ran out?' });
  await expect(dialog).toBeVisible();
  await expect(dialog).toContainText("it can't be resumed");
  for (const name of ['Clean the price list', 'Draft the welcome email', 'Sort the returns']) await expect(dialog).toContainText(name);
  await expect(dialog).not.toContainText('Prepare the quarterly report');
  await dialog.getByRole('button', { name: 'Cancel' }).click();
  await expect(dialog).toBeHidden();
  expect(host.state.changes).toEqual([]);   // Cancel sends nothing
  const before = host.state.lists;
  host.state.tasks = [task('t-ok', 'Prepare the quarterly report', 'paused', 2, 'paused by the person'), task('t-run', 'Answer the inbox', 'active', 4)];
  await all.click();
  await dialog.getByRole('button', { name: 'Stop 3 tasks' }).click();
  await expect(dialog).toBeHidden();
  expect(host.state.changes).toEqual([
    { path: '/api/tasks/t-a/state', body: { state: 'stopped', expected_revision: 3 } },
    { path: '/api/tasks/t-b/state', body: { state: 'stopped', expected_revision: 7 } },
    { path: '/api/tasks/t-c/state', body: { state: 'stopped', expected_revision: 1 } },
  ]);
  expect(host.state.lists).toBeGreaterThan(before);
  await expect(section(page).getByRole('listitem')).toHaveCount(2);
  await expect(all).toHaveCount(0);
});

test('a Stop all that is refused says how many were not stopped, in the usual refusal words', async ({ page }) => {
  const host = await install(page, [ranOut('t-a', 'Clean the price list', 3), ranOut('t-b', 'Draft the welcome email', 7)]);
  host.answer(409, { detail: 'This task changed since you last looked. The list has been refreshed; try again.', reason: 'stale' });
  await page.goto(STUDIO);
  await page.getByRole('button', { name: 'Stop all that ran out' }).click();
  await page.getByRole('dialog').getByRole('button', { name: 'Stop 2 tasks' }).click();
  await expect.poll(() => host.state.changes.length).toBe(2);   // one refusal does not stop the others from being tried
  await expect(section(page).getByRole('alert')).toHaveText('2 of 2 tasks could not be stopped. This task changed since you last looked. The list has been refreshed; try again.');
});

test('a token that may only read sees the ran-out tasks and no Stop all', async ({ page }) => {
  const host = await install(page, [ranOut('t-a', 'Clean the price list', 3), ranOut('t-b', 'Draft the welcome email', 7)]);
  host.state.canControl = false;
  await page.goto(STUDIO);
  await expect(section(page).getByRole('listitem')).toHaveCount(2);
  await expect(section(page).getByRole('listitem').first()).toContainText('Its time or allowance ran out');
  await expect(section(page).getByRole('button')).toHaveCount(0);
});

for (const theme of ['light', 'dark'] as const) {
  test(`the section reads in ${theme} mode and keeps every row inside itself on a phone`, async ({ page }, info) => {
    await install(page, [task('t-run', 'Prepare the quarterly report for the whole month of September, with every shop', 'active'),
      task('t-pause', 'Clean the price list', 'paused', 3), ranOut('t-over-a', 'Sort the returns for the whole month of September, with every shop'), ranOut('t-over-b', 'Draft the welcome email')]);
    await page.setViewportSize({ width: 390, height: 800 });
    await page.goto(STUDIO);
    await page.evaluate(mode => document.documentElement.setAttribute('data-theme', mode), theme);
    // AgentPage.css stacks the panes and gives the Brain pane the whole phone width; the bare fixture has no AgentPage.
    await page.addStyleTag({ content: '.designer-studio { flex-direction: column !important; } .designer-conversation { width: 100% !important; } .designer-proposal { display: none !important; }' });
    await expect(section(page).getByRole('listitem')).toHaveCount(4);
    await expect(section(page).getByRole('button', { name: 'Stop all that ran out' })).toBeVisible();
    for (const row of await section(page).getByRole('listitem').all()) {
      const box = (await row.boundingBox())!;
      for (const part of await row.locator('button, [dir=auto]').all()) {
        const inner = (await part.boundingBox())!;
        expect(inner.x).toBeGreaterThanOrEqual(box.x - 1);
        expect(inner.x + inner.width).toBeLessThanOrEqual(box.x + box.width + 1);
      }
    }
    await page.screenshot({ path: info.outputPath(`task-control-${theme}-390.png`) });
    await page.setViewportSize({ width: 1440, height: 900 });
    await page.screenshot({ path: info.outputPath(`task-control-${theme}-1440.png`) });
  });
}

test('a token that may only read shows the tasks and no buttons', async ({ page }) => {
  const host = await install(page, [task('t-run', 'Prepare the quarterly report', 'active'), task('t-pause', 'Clean the price list', 'paused', 3)]);
  host.state.canControl = false;
  await page.goto(STUDIO);
  const rows = section(page).getByRole('listitem');
  await expect(rows).toHaveCount(2);
  await expect(section(page).getByRole('button')).toHaveCount(0);
  await expect(rows.filter({ hasText: 'Clean the price list' }).getByText('Paused', { exact: true })).toBeVisible();
});

test('a stopped task that still holds a place is listed, says why and has no buttons', async ({ page }) => {
  await install(page, [task('t-held', 'Prepare the quarterly report', 'stopped', 5, 'cancelled'), task('t-run', 'Clean the price list', 'active')]);
  await page.goto(STUDIO);
  const held = section(page).getByRole('listitem').filter({ hasText: 'Prepare the quarterly report' });
  await expect(held.getByText('Stopped', { exact: true })).toBeVisible();
  await expect(held).toContainText('still counts toward your limit');
  await expect(held.getByRole('button')).toHaveCount(0);
  await expect(section(page).getByRole('listitem').filter({ hasText: 'Clean the price list' }).getByRole('button', { name: /^Pause/ })).toBeVisible();
});

test('a refusal is shown in the language the person chose, by its code, never in the host\'s English', async ({ page }) => {
  await page.addInitScript(() => localStorage.setItem('agentogami_studio_language', 'fa'));
  const host = await install(page, [task('t-run', 'Prepare the quarterly report', 'active', 4)]);
  host.answer(409, { detail: 'This task changed since you last looked. The list has been refreshed; try again.', reason: 'stale' });
  await page.goto('/e2e/task-control.html');
  await page.getByRole('button', { name: /^مکث/ }).click();
  const alert = page.getByRole('alert');
  await expect(alert).toHaveText('این کار از آخرین باری که دیدید تغییر کرده است. فهرست به‌روز شد؛ دوباره تلاش کنید.');
  await expect(alert).not.toContainText('changed since');
});

test('a refusal that says a step is unknown is shown in Persian by its code', async ({ page }) => {
  await page.addInitScript(() => localStorage.setItem('agentogami_studio_language', 'fa'));
  const host = await install(page, [task('t-pause', 'Prepare the quarterly report', 'paused', 3)]);
  host.answer(409, { detail: "A step's outcome isn't known yet, so this task can't be resumed.", reason: 'unknown_step' });
  await page.goto('/e2e/task-control.html');
  await page.getByRole('button', { name: /^ادامه/ }).click();
  await expect(page.getByRole('alert')).toHaveText('نتیجهٔ یکی از گام‌ها هنوز معلوم نیست، پس نمی‌شود این کار را ادامه داد.');
});

// a build's host-made task carries its `kind`, and Studio titles it in the person's language; another task shows its objective.
for (const language of ['en', 'fa'] as const) {
  test(`a host-made build task is titled in the person's language (${language})`, async ({ page }, info) => {
    await install(page, [{ ...task('t-imp', 'Improvement of the built agent', 'paused', 2, 'paused by the person'), kind: 'improvement' },
      { ...task('t-own', 'Clean the price list', 'active'), kind: null }]);
    if (language === 'fa') await page.addInitScript(() => localStorage.setItem('agentogami_studio_language', 'fa'));
    await page.goto(STUDIO);
    const region = page.locator('section.bg-tasks');
    await expect(region.getByRole('heading')).toHaveText(language === 'en' ? 'Background tasks' : 'کارهای پس‌زمینه');
    const rows = region.getByRole('listitem');
    await expect(rows).toHaveCount(2);
    await expect(rows.first()).toContainText(language === 'en' ? 'Improvement of the built agent' : 'بهبود دستیار ساخته‌شده');
    if (language === 'fa') await expect(region.getByText('Improvement of the built agent')).toHaveCount(0);
    await expect(rows.nth(1)).toContainText('Clean the price list');
    for (const width of language === 'en' ? [1280, 390] : [1280]) {
      await page.setViewportSize({ width, height: 900 });
      await page.screenshot({ path: info.outputPath(`tasks-kind-${language}-${width}.png`), fullPage: true });
    }
  });
}
