import { test, expect } from '@playwright/test';
import { installDesignReads } from './api-fixtures';
import { viewAs } from './view-as';

// Quick win 4 (UI review 2026-11-29): the Chat | Work switch is an Advanced-view control, so these journeys start in Advanced.
test.beforeEach(async ({ page }) => { await viewAs(page, 'advanced'); });

const isMode = (route: { request(): { url(): string } }) => new URL(route.request().url()).pathname.endsWith('/mode');

test('T05.30a Studio mode toggle persists across reload without starting a run', async ({ page }, info) => {
  await installDesignReads(page, 'test-workspace');
  let selected = 'work';
  const mutations: string[] = [];
  await page.route('**/v1/**', route => {
    if (route.request().method() !== 'GET') mutations.push(route.request().url());
    return route.fulfill({ json: { brain_agent_id: 'test-brain' } });
  });
  await page.route('http://127.0.0.1:5185/api/**', route => {
    if (!isMode(route)) return route.fallback();
    const request = route.request();
    expect(new URL(request.url()).pathname).toBe('/api/workspaces/test-workspace/sessions/brain%3Atest-workspace/mode');
    if (request.method() === 'PUT') {
      mutations.push(request.url());
      expect(request.postDataJSON()).toEqual({ selected_mode: 'chat' });
      selected = request.postDataJSON().selected_mode;
    }
    return route.fulfill({ json: { session_id: 'brain:test-workspace', selected_mode: selected, updated_at: null } });
  });
  await page.goto('/e2e/markdown.html?path=/workspaces/test-workspace/studio');
  const modes = page.getByRole('group', { name: 'Mode for the next run' });
  await expect(modes.getByRole('button', { name: 'Work', exact: true })).toHaveAttribute('aria-pressed', 'true');
  // REVIEW.md Phase A, A4: the chosen mode is a segmented choice (soft fill and a check), never a primary button.
  for (const name of ['Chat', 'Work']) {
    const item = modes.getByRole('button', { name, exact: true });
    await expect(item).toHaveClass(/ui-segmented__item/);
    await expect(item).not.toHaveClass(/ui-button--primary/);
  }
  await modes.getByRole('button', { name: 'Chat', exact: true }).click();
  await expect(modes.getByRole('button', { name: 'Chat', exact: true })).toHaveAttribute('aria-pressed', 'true');
  await page.reload();
  await expect(modes.getByRole('button', { name: 'Chat', exact: true })).toHaveAttribute('aria-pressed', 'true');
  expect(mutations).toEqual([expect.stringContaining('/mode')]);
  await page.screenshot({ path: info.outputPath('studio-mode.png') });
});

test('T05.30 account change discards a pending selection and its late response', async ({ page }) => {
  await installDesignReads(page, 'test-workspace');
  await page.addInitScript(() => localStorage.setItem('agentogami_token', 'mode-test-old-user'));
  await page.route('**/v1/**', route => route.fulfill({ json: { brain_agent_id: 'test-brain' } }));
  let pending: (() => void) | undefined;
  await page.route('http://127.0.0.1:5185/api/**', async route => {
    if (!isMode(route)) return route.fallback();
    const request = route.request();
    if (request.method() === 'PUT') await new Promise<void>(resolve => { pending = resolve; });
    await route.fulfill({ json: { session_id: 'brain:test-workspace',
      selected_mode: request.method() === 'PUT' ? 'work' : 'chat', updated_at: null } });
  });
  await page.goto('/e2e/markdown.html?path=/workspaces/test-workspace/studio');
  const modes = page.getByRole('group', { name: 'Mode for the next run' });
  await expect(modes.getByRole('button', { name: 'Chat', exact: true })).toHaveAttribute('aria-pressed', 'true');
  const saving = page.waitForRequest(request => request.method() === 'PUT');
  await modes.getByRole('button', { name: 'Work', exact: true }).click();
  await saving;
  try {
    // Same public auth helper used by the account dialog and storage event.
    await page.evaluate(async () => {
      const client = await import('/src/api/client.ts');
      client.setApiToken('mode-test-new-user');
    });
    await expect(modes.getByRole('button', { name: 'Chat', exact: true })).toBeEnabled();
    const settled = page.waitForResponse(response => response.request().method() === 'PUT');
    pending?.();
    await settled;
    await expect(modes.getByRole('button', { name: 'Chat', exact: true })).toHaveAttribute('aria-pressed', 'true');
  } finally { pending?.(); }
});

test('T05.30 mode read and save errors keep the saved choice and offer recovery', async ({ page }) => {
  await installDesignReads(page, 'test-workspace');
  await page.route('**/v1/**', route => route.fulfill({ json: { brain_agent_id: 'test-brain' } }));
  // The page may read the mode more than once while it loads, so reads fail until the person retries.
  let recovered = false;
  let writes = 0;
  await page.route('http://127.0.0.1:5185/api/**', route => {
    if (!isMode(route)) return route.fallback();
    const failed = route.request().method() === 'GET' ? !recovered : ++writes === 1;
    return route.fulfill(failed ? { status: 503, json: { error: 'Mode is unavailable. Please try again.' } }
      : { json: { session_id: 'brain:test-workspace', selected_mode: writes > 1 ? 'chat' : 'work', updated_at: null } });
  });
  await page.goto('/e2e/markdown.html?path=/workspaces/test-workspace/studio');
  const modes = page.getByRole('group', { name: 'Mode for the next run' });
  await expect(modes.getByRole('alert')).toContainText('Mode is unavailable');
  await expect(modes.getByRole('button', { name: 'Work', exact: true })).toBeDisabled();
  recovered = true;
  await modes.getByRole('button', { name: 'Try again' }).click();
  await expect(modes.getByRole('button', { name: 'Work', exact: true })).toHaveAttribute('aria-pressed', 'true');
  await modes.getByRole('button', { name: 'Chat', exact: true }).click();
  await expect(modes.getByRole('alert')).toContainText('Mode is unavailable');
  await expect(modes.getByRole('button', { name: 'Work', exact: true })).toHaveAttribute('aria-pressed', 'true');
  await modes.getByRole('button', { name: 'Chat', exact: true }).click();
  await expect(modes.getByRole('button', { name: 'Chat', exact: true })).toHaveAttribute('aria-pressed', 'true');
  await expect(modes.getByRole('alert')).toHaveCount(0);
});

test('T05.30 cached Studio remount retires an older GET before saving Work', async ({ page }) => {
  await installDesignReads(page, 'test-workspace');
  await page.route('**/v1/**', route => route.fulfill({ json: { brain_agent_id: 'test-brain' } }));
  let holdRead = false;
  let selected = 'chat';
  let release: (() => void) | undefined;
  const writes: string[] = [];
  await page.route('http://127.0.0.1:5185/api/**', async route => {
    if (!isMode(route)) return route.fallback();
    const request = route.request();
    expect(new URL(request.url()).pathname).toBe('/api/workspaces/test-workspace/sessions/brain%3Atest-workspace/mode');
    if (request.method() === 'PUT') {
      writes.push(request.url());
      expect(request.postDataJSON()).toEqual({ selected_mode: 'work' });
      selected = 'work';
    }
    const snapshot = selected;
    if (request.method() === 'GET' && holdRead) {
      holdRead = false;
      await new Promise<void>(resolve => { release = resolve; });
    }
    await route.fulfill({ json: { session_id: 'brain:test-workspace', selected_mode: snapshot, updated_at: null } });
  });
  await page.goto('/e2e/markdown.html?path=/workspaces/test-workspace/studio-remount');
  const modes = page.getByRole('group', { name: 'Mode for the next run' });
  const pending = page.getByLabel('Pending mode reads');
  await expect(modes.getByRole('button', { name: 'Chat', exact: true })).toHaveAttribute('aria-pressed', 'true');
  await expect(pending).toHaveText('0');
  await page.getByRole('button', { name: 'Hide Studio' }).click();
  await expect(modes).toHaveCount(0);
  const reread = page.waitForRequest(request => request.method() === 'GET' && request.url().endsWith('/mode'));
  holdRead = true; // The remount's own read is the one held open.
  await page.getByRole('button', { name: 'Show Studio' }).click();
  await reread;
  await expect(pending).toHaveText('1');
  await expect(modes.getByRole('button', { name: 'Chat', exact: true })).toHaveAttribute('aria-pressed', 'true');
  try {
    await modes.getByRole('button', { name: 'Work', exact: true }).click();
    await expect(modes.getByRole('button', { name: 'Work', exact: true })).toHaveAttribute('aria-pressed', 'true');
    const late = page.waitForResponse(response => response.request().method() === 'GET' && response.url().endsWith('/mode'));
    release?.();
    await (await late).finished();
    await expect(pending).toHaveText('0');
    await expect(modes.getByRole('button', { name: 'Work', exact: true })).toHaveAttribute('aria-pressed', 'true');
    await page.reload();
    await expect(modes.getByRole('button', { name: 'Work', exact: true })).toHaveAttribute('aria-pressed', 'true');
    expect(writes).toEqual([expect.stringContaining('/mode')]);
  } finally { release?.(); }
});
