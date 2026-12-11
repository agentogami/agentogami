import { expect, test } from '@playwright/test';
import { viewAs } from './view-as';

test('T05.16 native host persists design chat, queues after completion, stops and answers typed questions', async ({ page, request }) => {
  const base = process.env.STUDIO_NATIVE_BASE!;
  const workspace = process.env.STUDIO_NATIVE_WORKSPACE!;
  const token = process.env.STUDIO_NATIVE_TOKEN!;
  expect(base).toMatch(/^http:\/\/127\.0\.0\.1:\d+$/);
  expect(workspace).toMatch(/^ws_[0-9a-f]{12}$/);
  await page.addInitScript(value => localStorage.setItem('agentogami_token', value), token);
  // the saved proposal and the Chat | Work switch are Advanced-view surfaces since the Studio redesign (e2e/view-as.ts)
  await viewAs(page, 'advanced');
  // Peripheral legacy chrome only. Native starts/reads/SSE/decisions remain on
  // the actual host; a legacy brain POST is always a test failure.
  await page.route('**/v1/**', route => {
    expect(route.request().method()).toBe('GET');
    return route.fulfill({ json: { pending: [], agents: [], workspaces: [], choices: [] } });
  });
  const admissions: { input: string; request_key: string; mode?: string }[] = [];
  const streams: URL[] = [];
  const received = await page.context().newCDPSession(page);
  await received.send('Network.enable');
  let cursor = 0;
  let attemptReceived = false;
  received.on('Network.eventSourceMessageReceived', event => {
    if (event.eventName === 'attempt.admitted') attemptReceived = true;
    if (event.eventName.startsWith('run.') || event.eventName.startsWith('attempt.') || event.eventName.startsWith('segment.')) {
      const seq = Number(event.eventId);
      if (Number.isSafeInteger(seq) && seq > cursor) cursor = seq;
    }
  });
  page.on('request', value => {
    if (value.method() === 'POST' && /\/api\/sessions\/.+\/runs$/.test(value.url())) admissions.push(value.postDataJSON());
    if (/\/api\/runs\/.+\/events\?/.test(value.url())) streams.push(new URL(value.url()));
  });
  await page.goto(`/workspaces/${workspace}/studio`);
  await expect(page.getByText('A native saved proposal.', { exact: true })).toBeVisible();
  await page.getByRole('button', { name: 'Chat', exact: true }).click();
  await expect(page.getByRole('button', { name: 'Chat', exact: true })).toHaveAttribute('aria-pressed', 'true');
  const box = page.getByRole('textbox', { name: 'Message your designer' });
  await box.fill('Native first request');
  await page.getByRole('button', { name: 'Send', exact: true }).click();
  await expect(page.getByRole('button', { name: 'Stop', exact: true })).toBeVisible();
  await expect.poll(() => attemptReceived).toBe(true);
  const disconnectedAt = cursor;
  expect((await request.post(`${base}/_test/disconnect-streams`)).ok()).toBe(true);
  await expect(page.getByText('Connection lost', { exact: true })).toBeVisible();
  expect((await request.post(`${base}/_test/reconnect-streams`)).ok()).toBe(true);
  await page.getByRole('button', { name: 'Retry connection', exact: true }).click();
  await expect.poll(() => streams.length).toBe(3);
  expect(streams.at(-1)!.searchParams.get('after_seq')).toBe(String(disconnectedAt));
  await box.fill('Native queued request');
  await box.press('Enter');
  await expect(page.getByText('Queued message', { exact: true })).toBeVisible();
  expect(admissions).toHaveLength(1);
  expect((await request.post(`${base}/_test/release-first`)).ok()).toBe(true);
  await expect.poll(() => admissions.length).toBe(2);
  expect(admissions[1].input).toBe('Native queued request');
  expect(admissions[1].request_key).not.toBe(admissions[0].request_key);
  await expect.poll(async () => (await (await request.get(`${base}/_test/state`)).json()).second_started).toBe(true);
  await page.getByRole('button', { name: 'Stop', exact: true }).click();
  await expect(page.getByText('Stopped by you', { exact: true })).toBeVisible();
  const count = admissions.length;
  await page.reload();
  await expect(page.getByText('Native first request', { exact: true })).toBeVisible();
  await expect(page.getByText('Native saved answer.', { exact: true })).toHaveCount(1);
  await expect(page.getByText('A native saved proposal.', { exact: true })).toBeVisible();
  await expect(page.getByText('Stopped by you', { exact: true })).toBeVisible();
  expect(admissions).toHaveLength(count);
  expect(streams.length).toBeGreaterThan(0);
  expect(streams.every(url => /^\d+$/.test(url.searchParams.get('after_seq') || ''))).toBe(true);
  await box.fill('Ask about the inbox');
  await page.getByRole('button', { name: 'Send', exact: true }).click();
  await page.getByRole('button', { name: 'Support (Recommended)', exact: true }).click();
  await expect(page.getByText('Native answer after question.', { exact: true })).toHaveCount(1);
  expect(admissions.at(-1)).toMatchObject({ input: 'Support', mode: 'chat' });
  expect(admissions.at(-1)!.request_key).toMatch(/^question:/);
  await expect(page.getByText('Saved', { exact: true })).toHaveCount(1);
});
