import { expect, test } from '@playwright/test';
import { writeFileSync } from 'node:fs';
import { viewAs } from './view-as';

// Quick win 4 (UI review 2026-11-29): the Chat | Work switch is an Advanced-view control, so these journeys start in Advanced.
test.beforeEach(async ({ page }) => { await viewAs(page, 'advanced'); });

test('T05.30 canonical fresh Chat survives UI reload and exact lost-202 retry after selecting Work', async ({ page, request }, info) => {
  test.setTimeout(60_000);
  const base = process.env.STUDIO_NATIVE_BASE!;
  const workspace = process.env.STUDIO_NATIVE_WORKSPACE!;
  const token = process.env.STUDIO_NATIVE_TOKEN!;
  const session = process.env.STUDIO_NATIVE_FRESH_SESSION!;
  const fresh = process.env.STUDIO_NATIVE_FRESH_RUN!;
  expect(base).toMatch(/^http:\/\/127\.0\.0\.1:\d+$/);
  expect(session).toMatch(/^session_[0-9a-f]{32}$/);
  const headers = { Authorization: `Bearer ${token}` };
  const modePath = `${base}/api/workspaces/${workspace}/sessions/${session}/mode`;
  const transcriptPath = `${base}/api/workspaces/${workspace}/brain/transcript`;
  await page.addInitScript(value => localStorage.setItem('agentogami_token', value), token);
  // Existing peripheral chrome only; every native mode/read/start/SSE is real.
  await page.route('**/v1/**', route => {
    expect(route.request().method()).toBe('GET');
    return route.fulfill({ json: { pending: [], agents: [], workspaces: [], choices: [] } });
  });
  const admissions: { path: string; body: { input: string; request_key: string; mode?: string } }[] = [];
  let firstRunId = '';
  let retryRunId = '';
  await page.route('**/api/sessions/**/runs', async route => {
    const path = decodeURIComponent(new URL(route.request().url()).pathname);
    expect(path).toBe(`/api/sessions/${session}/runs`);
    admissions.push({ path, body: route.request().postDataJSON() });
    if (admissions.length <= 2) {
      const response = await route.fetch();
      expect(response.status()).toBe(202);
      const id = (await response.json()).run_id;
      if (admissions.length === 1) {
        firstRunId = id;
        // Lose a real successful POST reply after the host commits. No fake
        // admission/status/HTTP success response is ever supplied to the UI.
        return route.abort('failed');
      }
      retryRunId = id;
      return route.fulfill({ response });
    }
    return route.continue();
  });
  const chat = page.getByRole('button', { name: 'Chat', exact: true });
  const work = page.getByRole('button', { name: 'Work', exact: true });
  const box = page.getByRole('textbox', { name: 'Message Brain' });
  const selection = async () => {
    const response = await request.get(modePath, { headers });
    expect(response.status()).toBe(200);
    return response.json();
  };
  const transcript = async () => {
    const response = await request.get(transcriptPath, { headers });
    expect(response.status()).toBe(200);
    return response.json();
  };
  // A mode switch asks to stop a run the page has not yet read as ended. An answer's text can be on screen before that (it comes
  // from the conversation or the stream), so wait for the composer to stop showing work: it follows the same fact the switch does.
  const ended = async (answer: string) => {
    await expect(page.getByText(answer, { exact: true })).toHaveCount(1);
    await expect(page.locator('.studio-beam')).toBeVisible();
    await expect(page.locator('.studio-beam')).not.toHaveAttribute('data-state', 'thinking');
  };
  await page.goto(`/workspaces/${workspace}/studio`);
  await expect(page.getByText('Fresh native Chat answer.', { exact: true })).toHaveCount(1);
  await expect(chat).toHaveAttribute('aria-pressed', 'true');
  expect(await selection()).toEqual({ session_id: session, selected_mode: 'chat', updated_at: null });
  expect(await transcript()).toMatchObject({ session_id: session, latest_run_id: fresh });
  expect(admissions).toEqual([]);

  await ended('Fresh native Chat answer.');
  await work.click();
  await expect(work).toHaveAttribute('aria-pressed', 'true');
  expect(await selection()).toMatchObject({ session_id: session, selected_mode: 'work' });
  await page.reload();
  await expect(work).toHaveAttribute('aria-pressed', 'true');
  expect(await transcript()).toMatchObject({ session_id: session, latest_run_id: fresh });
  expect(admissions).toEqual([]);
  await ended('Fresh native Chat answer.');
  await chat.click();
  await expect(chat).toHaveAttribute('aria-pressed', 'true');
  await page.reload();
  await expect(chat).toHaveAttribute('aria-pressed', 'true');
  await expect(page.getByText('Fresh native Chat answer.', { exact: true })).toHaveCount(1);
  expect(admissions).toEqual([]);
  await page.screenshot({ path: info.outputPath('native-fresh-chat-reloaded.png'), fullPage: true });

  await box.fill('Fresh selected Chat request');
  await page.getByRole('button', { name: 'Send', exact: true }).click();
  await expect(page.getByRole('button', { name: 'Retry sending', exact: true })).toBeVisible();
  expect(admissions).toHaveLength(1);
  // 05.31: an unresolved attempt owns every gesture, the mode control included, until the exact retry resolves.
  await expect(work).toBeDisabled();
  expect(await selection()).toMatchObject({ session_id: session, selected_mode: 'chat' });
  await box.fill('Edited draft must not replace retry');
  await page.getByRole('button', { name: 'Retry sending', exact: true }).click();
  await expect(page.getByText('Fresh selected Chat answered.', { exact: true })).toHaveCount(1);
  expect(admissions).toHaveLength(2);
  expect(admissions[1]).toEqual(admissions[0]);
  expect(admissions[0].body).toEqual({ input: 'Fresh selected Chat request', request_key: expect.any(String) });
  expect(retryRunId).toBe(firstRunId);
  await expect(page).toHaveURL(new RegExp(`run=${firstRunId}`));

  await ended('Fresh selected Chat answered.');
  await work.click();
  await expect(work).toHaveAttribute('aria-pressed', 'true');
  expect(await selection()).toMatchObject({ session_id: session, selected_mode: 'work' });
  await box.fill('Fresh selected Work request');
  await page.getByRole('button', { name: 'Send', exact: true }).click();
  await expect(page.getByText('Fresh selected Work answered.', { exact: true })).toHaveCount(1);
  expect(admissions).toHaveLength(3);
  expect(admissions[2].body).toEqual({ input: 'Fresh selected Work request', request_key: expect.any(String) });
  expect(admissions[2].body.request_key).not.toBe(admissions[0].body.request_key);
  expect((await transcript()).session_id).toBe(session);
  await page.reload();
  await expect(work).toHaveAttribute('aria-pressed', 'true');
  await expect(page.getByText('Fresh selected Chat answered.', { exact: true })).toHaveCount(1);
  await expect(page.getByText('Fresh selected Work answered.', { exact: true })).toHaveCount(1);
  expect(admissions).toHaveLength(3);
  await page.screenshot({ path: info.outputPath('native-fresh-work-reloaded.png'), fullPage: true });
  writeFileSync(info.outputPath('native-fresh-observations.json'), JSON.stringify({
    session, fresh, firstRunId, retryRunId, admissions,
  }, null, 2));
});
