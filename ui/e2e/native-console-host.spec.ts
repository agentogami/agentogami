import { expect, test } from '@playwright/test';

test('T05.13 native designed console survives reconnect and reload, deduplicates submission and trusts terminal GET', async ({ page, request }, info) => {
  const base = process.env.CONSOLE_NATIVE_BASE!;
  const workspace = process.env.CONSOLE_NATIVE_WORKSPACE!;
  const token = process.env.CONSOLE_NATIVE_TOKEN!;
  const headers = { Authorization: `Bearer ${token}` };
  expect(base).toMatch(/^http:\/\/127\.0\.0\.1:\d+$/);
  expect(workspace).toMatch(/^ws_[0-9a-f]{12}$/);
  await page.addInitScript(value => localStorage.setItem('agentogami_token', value), token);
  const legacyWrites: string[] = [];
  // Only the unrelated legacy navigation chrome has a transport fixture.
  // Every /api start, result, SSE, cancellation and setup decision is real.
  await page.route('**/v1/**', route => {
    if (route.request().method() !== 'GET') legacyWrites.push(route.request().url());
    expect(route.request().method()).toBe('GET');
    return route.fulfill({ json: { pending: [], agents: [], workspaces: [], choices: [], messages: [] } });
  });
  const admissions: { input: string; request_key: string }[] = [];
  const streams: URL[] = [];
  let runId = '';
  let terminalGets = 0;
  let cursor = 0;
  let admittedAttempt = false;
  const cdp = await page.context().newCDPSession(page);
  await cdp.send('Network.enable');
  cdp.on('Network.eventSourceMessageReceived', event => {
    if (event.eventName === 'attempt.admitted') admittedAttempt = true;
    const seq = Number(event.eventId);
    if (Number.isSafeInteger(seq) && seq > cursor) cursor = seq;
  });
  page.on('request', value => {
    if (value.method() === 'POST' && value.url().endsWith(`/api/workspaces/${workspace}/agent/runs`)) admissions.push(value.postDataJSON());
    if (/\/api\/runs\/.+\/events\?/.test(value.url())) streams.push(new URL(value.url()));
  });
  page.on('response', async response => {
    if (response.request().method() === 'GET' && response.url().endsWith(`/api/workspaces/${workspace}/agent/runs/${runId}`)) {
      try { if ((await response.json()).status === 'completed') terminalGets += 1; } catch { /* navigation aborted its read */ }
    }
  });
  await page.goto(`/workspaces/${workspace}/try`);
  const box = page.getByRole('textbox', { name: 'Message your agent', exact: true });
  await box.fill('Native first request');
  const firstAdmission = page.waitForResponse(response => response.request().method() === 'POST'
    && response.url().endsWith(`/api/workspaces/${workspace}/agent/runs`));
  await page.getByRole('button', { name: 'Send', exact: true }).dblclick();
  const start = await firstAdmission;
  expect(start.status()).toBe(202);
  runId = (await start.json()).run_id;
  await expect.poll(() => admissions.length).toBe(1);
  const body = admissions[0];
  expect(body.request_key).toMatch(/^[0-9a-f-]{36}$/);
  const replay = await request.post(`${base}/api/workspaces/${workspace}/agent/runs`, { headers, data: body });
  expect(replay.status()).toBe(202);
  expect((await replay.json()).run_id).toBe(runId);
  const changed = await request.post(`${base}/api/workspaces/${workspace}/agent/runs`, { headers, data: { ...body, input: 'Changed duplicate' } });
  expect(changed.status()).toBe(409);
  await expect.poll(() => admittedAttempt).toBe(true);
  await expect.poll(async () => (await (await request.get(`${base}/_test/state`)).json()).first_started).toBe(true);
  const disconnectedAt = cursor;
  expect(disconnectedAt).toBeGreaterThan(0);
  expect((await request.post(`${base}/_test/disconnect-streams`)).ok()).toBe(true);
  await expect(page.getByText('Connection lost', { exact: true })).toBeVisible();
  expect(streams).toHaveLength(2);
  expect(streams[1].searchParams.get('after_seq')).toBe(String(disconnectedAt));
  expect((await request.post(`${base}/_test/reconnect-streams`)).ok()).toBe(true);
  await page.getByRole('button', { name: 'Retry connection', exact: true }).click();
  await expect.poll(() => streams.length).toBe(3);
  expect(streams[2].searchParams.get('after_seq')).toBe(String(disconnectedAt));
  await page.reload();
  await expect(page.getByRole('button', { name: 'Stop', exact: true })).toBeVisible();
  expect(admissions).toHaveLength(1);
  expect((await request.post(`${base}/_test/release-first`)).ok()).toBe(true);
  await expect.poll(async () => (await (await request.get(`${base}/api/runs/${runId}`, { headers })).json()).status).toBe('completed');
  await expect.poll(async () => (await (await request.get(`${base}/_test/state`)).json()).result_waiting).toBe(true);
  await expect(page.getByText('Saved', { exact: true })).toHaveCount(0);
  expect(terminalGets).toBe(0);
  expect((await request.post(`${base}/_test/release-result`)).ok()).toBe(true);
  await expect(page.getByText('Native designed saved answer.', { exact: true })).toHaveCount(1);
  await expect(page.getByText('Saved', { exact: true })).toHaveCount(1);
  await expect.poll(() => terminalGets).toBeGreaterThan(0);
  await page.screenshot({ path: info.outputPath('native-console-saved.png'), fullPage: true });

  const otherWorkspace = process.env.CONSOLE_NATIVE_OTHER_WORKSPACE!;
  const foreignWorkspace = process.env.CONSOLE_NATIVE_FOREIGN_WORKSPACE!;
  for (const path of [otherWorkspace, foreignWorkspace]) {
    expect((await request.get(`${base}/api/workspaces/${path}/agent/runs/${runId}`, { headers })).status()).toBe(404);
  }
  expect((await request.get(`${base}/api/workspaces/${workspace}/agent/runs/${runId}`, {
    headers: { Authorization: `Bearer ${process.env.CONSOLE_NATIVE_OTHER_TOKEN}` },
  })).status()).toBe(404);
  expect((await request.post(`${base}/api/workspaces/${foreignWorkspace}/agent/runs`, {
    headers, data: { input: 'Forbidden foreign start', request_key: 'foreign-start' },
  })).status()).toBe(404);

  await box.fill('Native request to stop');
  await page.getByRole('button', { name: 'Send', exact: true }).click();
  await expect.poll(async () => (await (await request.get(`${base}/_test/state`)).json()).second_started).toBe(true);
  await page.getByRole('button', { name: 'Stop', exact: true }).click();
  await expect(page.getByText('Stopped by you', { exact: true })).toBeVisible();
  expect(admissions).toHaveLength(2);
  expect(admissions[1].request_key).not.toBe(admissions[0].request_key);
  expect(legacyWrites).toEqual([]);
});
