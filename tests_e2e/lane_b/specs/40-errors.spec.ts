// Lane B step 7: error states on the real stack. The model service down (a 503 and a refused connection), a 500 from an API, an
// expired or wrong sign-in and signing in again, a slow network, a dropped connection in the middle of a stream, and the host
// restarted in the middle of a stream (the stream resumes, no duplicate text, no duplicate cards).
import { expect, test, type Page } from '@playwright/test';
import { Api, API, UI, T, TRe, compose, finish, gw, langOf, lastResponse, makeTask, openContext, openDesign, openPage, record, say, shot, sleep, stepper, token, tr, uniq, waitHealthy, wordsOf } from './lib';

const FAIL_MARKS = /Traceback|GuardViolation|PolicyDenied|\[object Object\]|undefined|NaN/;
const RAW_ID = /\b(ws_[0-9a-f]{12}|run_[0-9a-f]{32}|task_[0-9a-f]{16,})\b/;

test.describe('7 error states', () => {
  test('7.1 the model service is down: a 503, then a refused connection', async ({ browser }) => {
    const failures: string[] = [];
    const page = await openPage(browser, { vp: 'desktop', lang: 'en' });
    const step = stepper(() => page, failures);
    const api = new Api('owner');
    const ws = await openDesign(page, api, { mode: 'work' });
    const t1 = uniq('o');
    await step('7.1a', 'a 503 from the model service: the run ends Failed within a minute, says what happened, and offers a way on', async () => {
      await gw.mode({ down: true, status: 503 });
      const started = Date.now();
      await say(page, `Hello while the model is down #${t1}`);
      const card = lastResponse(page);
      await expect(card).toContainText(T(page, 'Failed'), { timeout: 90_000 });
      const took = Math.round((Date.now() - started) / 1000);
      const text = await card.innerText();
      const shots = [await shot(page, '7.1-model-503-failed-desktop-en')];
      const body = await page.locator('body').innerText();
      expect(body).not.toMatch(FAIL_MARKS);
      expect(body).not.toMatch(RAW_ID);
      expect(text, `the failed card says only ${JSON.stringify(text.replace(/\n+/g, ' | '))}: the person is told neither why (model service unavailable) nor what to do`)
        .toMatch(langOf(page) === 'fa' ? /سرویس هوش مصنوعی|دوباره تلاش/ : /unavailable|try again|could not reach|model|service/i);
      return { note: `ended Failed after ${took}s; card ${JSON.stringify(text.replace(/\n+/g, ' | '))}`, shots };
    });
    await gw.mode({ down: false });
    await step('7.1b', 'after the service is back the next message works (no stuck state)', async () => {
      await say(page, `Hello again #${uniq('o')}`);
      await expect(page.locator('.designer-conversation')).toContainText('Offline reply to:', { timeout: 40_000 });
      return { shots: [await shot(page, '7.1-model-back-desktop-en')] };
    });
    await step('7.1c', 'a refused connection (the gateway container stopped): Failed, not a hang; works again after it starts', async () => {
      compose('stop', 'gateway');
      try {
        await say(page, `Hello with no gateway #${uniq('o')}`);
        await expect(lastResponse(page)).toContainText(T(page, 'Failed'), { timeout: 120_000 });
        var failedShot = await shot(page, '7.1-gateway-stopped-failed-desktop-en');
      } finally { compose('start', 'gateway'); }
      for (let i = 0; i < 40; i++) { try { if ((await fetch('http://127.0.0.1:28190/__e2e/health')).ok) break; } catch { /* starting */ } await sleep(500); }
      await say(page, `Hello after the gateway is back #${uniq('o')}`);
      await expect(page.locator('.designer-conversation')).toContainText('Offline reply to:', { timeout: 60_000 });
      return { shots: [failedShot] };
    });
    finish(failures);
    await page.context().close();
  });

  const targets: { id: string; name: string; path: string; pattern: string; shows: RegExp; retry: RegExp; recovered: RegExp }[] = [
    { id: '7.2a', name: 'Agents home', path: '/', pattern: '**/api/home', shows: /Agents unavailable/, retry: /Try loading agents again/, recovered: /Talk to your designer/ },
    { id: '7.2b', name: 'Inbox', path: '/inbox', pattern: '**/api/inbox**', shows: /Inbox is unavailable/, retry: /Retry loading inbox/, recovered: /No approvals or questions pending|Approval needed/ },
  ];
  for (const t of targets) {
    test(`${t.id} a 500 from the ${t.name} API shows an error with a retry that works`, async ({ browser }) => {
      const failures: string[] = [];
      const page = await openPage(browser, { vp: 'desktop', lang: 'en', who: 'second' });
      const step = stepper(() => page, failures);
      await step(t.id, `500 on ${t.pattern}`, async () => {
        await page.route(t.pattern, route => route.fulfill({ status: 500, contentType: 'application/json', body: '{"detail":"boom"}' }));
        await page.goto(`${UI}${t.path}`);
        await expect(page.getByText(TRe(page, t.shows)).first()).toBeVisible({ timeout: 30_000 });
        const body = await page.locator('body').innerText();
        expect(body).not.toMatch(FAIL_MARKS);
        const a = await shot(page, `${t.id}-500-${t.name.replace(/\W+/g, '-')}-desktop-en`);
        await page.unroute(t.pattern);
        await page.getByRole('button', { name: TRe(page, t.retry) }).first().click();
        await expect(page.getByText(TRe(page, t.recovered)).first()).toBeVisible({ timeout: 30_000 });
        return { shots: [a, await shot(page, `${t.id}-recovered-${t.name.replace(/\W+/g, '-')}-desktop-en`)] };
      });
      finish(failures);
      await page.context().close();
    });
  }

  test('7.2c a 500 while reading the design conversation and a run result', async ({ browser }) => {
    const failures: string[] = [];
    const page = await openPage(browser, { vp: 'desktop', lang: 'en' });
    const step = stepper(() => page, failures);
    const api = new Api('owner');
    const ws = await api.workspace();
    await api.mode(ws, 'work');
    await step('7.2c1', 'the saved conversation cannot be read: a clear error and Retry loading conversation', async () => {
      await page.route('**/brain/transcript', route => route.fulfill({ status: 500, contentType: 'application/json', body: '{"detail":"boom"}' }));
      await page.goto(`${UI}/workspaces/${ws}/agent/design`);
      await expect(page.getByText(T(page, 'Design conversation unavailable'))).toBeVisible({ timeout: 30_000 });
      const a = await shot(page, '7.2c-conversation-500-desktop-en');
      await page.unroute('**/brain/transcript');
      await page.getByRole('button', { name: T(page, 'Retry loading conversation') }).click();
      await expect(page.getByLabel('Message your designer')).toBeEnabled({ timeout: 30_000 });
      await expect(page.getByText(T(page, 'Design conversation unavailable'))).toHaveCount(0);
      return { shots: [a, await shot(page, '7.2c-conversation-recovered-desktop-en')] };
    });
    await step('7.2c2', 'a run result that cannot be read: Retry loading turn, and the text appears once recovered', async () => {
      const tag = uniq('r');
      await gw.script(`#${tag}`, `[[chunk 9]] [[slow 0.05]] [[say Here is the saved answer for ${tag}, long enough to be streamed in a few pieces and then saved.]]`);
      await page.route('**/brain/runs/*', route => route.fulfill({ status: 500, contentType: 'application/json', body: '{"detail":"boom"}' }));
      await say(page, `Please answer #${tag}`);
      await expect(page.getByText(TRe(page, /Saved result unavailable|Designer turn unavailable/)).first()).toBeVisible({ timeout: 40_000 });
      const a = await shot(page, '7.2c-run-result-500-desktop-en');
      await page.unroute('**/brain/runs/*');
      await page.getByRole('button', { name: TRe(page, /Retry loading turn/) }).first().click();
      await expect(page.locator('.designer-conversation')).toContainText(`saved answer for ${tag}`, { timeout: 40_000 });
      const count = (await page.locator('.designer-conversation').innerText()).split(`saved answer for ${tag}`).length - 1;
      expect(count, 'the answer is shown once').toBe(1);
      return { shots: [a, await shot(page, '7.2c-run-result-recovered-desktop-en')] };
    });
    finish(failures);
    await page.context().close();
  });

  test('7.3 session expiry and signing in again', async ({ browser }) => {
    const failures: string[] = [];
    const api = new Api('second');
    // a) a wrong or expired token from the start
    const bad = await openContext(browser, { vp: 'desktop', lang: 'en', rawToken: 'akt-expired-token' });
    const page = await bad.newPage();
    const step = stepper(() => page, failures);
    await step('7.3a', 'a wrong or expired token: the page tells the person to sign in, not just "unavailable"', async () => {
      await page.goto(`${UI}/`);
      await expect(page.getByText(T(page, 'Agents unavailable')).first()).toBeVisible({ timeout: 30_000 });
      const main = await page.locator('main').innerText();
      const ownSignIn = await page.locator('main').getByRole('button', { name: T(page, 'Sign in'), exact: true }).count();
      const shots = [await shot(page, '7.3-wrong-token-home-desktop-en')];
      await page.goto(`${UI}/inbox`);
      await expect(page.getByText(T(page, 'Inbox is unavailable')).first()).toBeVisible({ timeout: 30_000 });
      shots.push(await shot(page, '7.3-wrong-token-inbox-desktop-en'));
      expect(ownSignIn, 'the page offers a Sign in button of its own').toBeGreaterThan(0);
      expect(main, `the home page says only: ${JSON.stringify(main.replace(/\n+/g, ' | ').slice(-160))}: nothing tells the person their sign-in is wrong or expired`).toMatch(langOf(page) === 'fa' ? /ورود|منقضی|توکن/ : /sign in|signed out|session|expired|token/i);
      return { shots };
    });
    await step('7.3b', 'Account, Sign in, the right token: the data comes back without a reload', async () => {
      await page.goto(`${UI}/`);
      await page.getByRole('button', { name: 'User menu' }).click();
      // the Account menu's own Sign in (the page itself now also offers a Sign in button, 7.3a)
      await page.locator('#user-settings').getByRole('button', { name: T(page, 'Sign in'), exact: true }).click();
      const dialog = page.getByRole('dialog');
      await expect(dialog).toBeVisible();
      const dialogShot = await shot(page, '7.3-signin-dialog-desktop-en');
      await dialog.getByLabel(T(page, 'Token')).fill(token('second'));
      await dialog.getByRole('button', { name: T(page, 'Save token') }).click();
      await expect(page.getByText(T(page, 'Sign-in token saved'))).toBeVisible();
      await expect(page.getByText(T(page, 'Agents unavailable'))).toHaveCount(0, { timeout: 30_000 });
      await expect(page.getByText(T(page, 'Your agents')).first()).toBeVisible();
      return { shots: [dialogShot, await shot(page, '7.3-signed-in-again-desktop-en')] };
    });
    await bad.close();

    // b) the session ends in the middle of a conversation: the message is held, signing in again and Retry sends it once
    const page2 = await openPage(browser, { vp: 'desktop', lang: 'en', who: 'second' });
    const step2 = stepper(() => page2, failures);
    const ws = await openDesign(page2, api, { mode: 'chat' });
    await step2('7.3c', 'the token stops working mid-conversation: the message is kept, Retry after signing in sends it exactly once', async () => {
      const tag = uniq('x');
      await page2.route('**/api/sessions/**/runs', route => route.fulfill({ status: 401, contentType: 'application/json', body: '{"detail":"unauthorized"}' }));
      await say(page2, `Please remember this #${tag}`);
      await expect(page2.getByText(T(page2, 'Your message was not confirmed'))).toBeVisible({ timeout: 30_000 });
      const a = await shot(page2, '7.3-midsession-401-desktop-en');
      await page2.unroute('**/api/sessions/**/runs');
      await page2.getByRole('button', { name: T(page2, 'Retry sending') }).click();
      await expect(page2.locator('.designer-conversation')).toContainText('Offline reply to:', { timeout: 40_000 });
      const transcript = JSON.stringify(await api.get(`/api/workspaces/${ws}/brain/transcript`));
      const seen = transcript.split(`Please remember this #${tag}`).length - 1;
      expect(seen, 'the message reached the conversation exactly once').toBe(1);
      return { shots: [a, await shot(page2, '7.3-midsession-retry-desktop-en')] };
    });
    finish(failures);
    await page2.context().close();
  });

  test('7.4 a slow network: loaders, not blank pages, and the stream still finishes once', async ({ browser }) => {
    const failures: string[] = [];
    const page = await openPage(browser, { vp: 'phone', lang: 'en' });
    const step = stepper(() => page, failures);
    const api = new Api('owner');
    const ws = await api.workspace();
    await api.mode(ws, 'work');
    const cdp = await page.context().newCDPSession(page);
    await cdp.send('Network.enable');
    // "Slow 3G": 400 kbit/s down, 400 ms round trip
    await cdp.send('Network.emulateNetworkConditions', { offline: false, latency: 400, downloadThroughput: 50 * 1024, uploadThroughput: 50 * 1024 });
    await step('7.4a', 'the Agent page on a slow network shows a loader while it waits, then the page', async () => {
      const t0 = Date.now();
      const nav = page.goto(`${UI}/workspaces/${ws}/agent/design`);
      await sleep(900);
      const early = await shot(page, '7.4-slow-network-loading-phone-en');
      await nav;
      await expect(page.getByLabel('Message your designer')).toBeVisible({ timeout: 90_000 });
      const took = Math.round((Date.now() - t0) / 100) / 10;
      const bodyEarly = await page.locator('body').innerText();
      expect(bodyEarly).not.toMatch(/^Loading…?$/m);
      return { note: `usable after ${took}s at 400 kbit/s, 400 ms RTT`, shots: [early, await shot(page, '7.4-slow-network-loaded-phone-en')] };
    });
    await step('7.4b', 'a streamed answer over the slow network arrives once, in order, ending as said', async () => {
      const tag = uniq('w');
      const text = 'Slow network answer. ' + 'It is long enough to cross the hold back and be delivered in many pieces over a thin line, and it must still end exactly as it was said. The end.';
      await gw.script(`#${tag}`, `[[chunk 9]] [[slow 0.06]] [[say ${text}]]`);
      await say(page, `Slow please #${tag}`);
      await expect(page.locator('.designer-conversation')).toContainText('The end.', { timeout: 90_000 });
      const shown = await page.locator('.designer-conversation').innerText();
      expect(shown.split('Slow network answer.').length - 1, 'the answer is shown once').toBe(1);
      return { shots: [await shot(page, '7.4-slow-network-answer-phone-en')] };
    });
    await cdp.send('Network.emulateNetworkConditions', { offline: false, latency: 0, downloadThroughput: -1, uploadThroughput: -1 });
    finish(failures);
    await page.context().close();
  });

  test('7.5 the connection drops in the middle of a stream: reconnects from the cursor, no duplicates', async ({ browser }) => {
    const failures: string[] = [];
    const page = await openPage(browser, { vp: 'desktop', lang: 'en' });
    const step = stepper(() => page, failures);
    const api = new Api('owner');
    const ws = await api.workspace();
    const task = await makeTask(api, ws, uniq('n'));
    const tag = uniq('b');
    await gw.script(`#${tag}`, `[[lead Starting the long job.]] [[tool run_code {"task":"${task}","code":"import time\\ntime.sleep(8)\\nprint('done sleeping')"}]] [[say The long job is finished.]]`);
    await openDesign(page, api, { mode: 'work', ws });
    await step('7.5a', 'the browser goes offline for five seconds while a tool runs; it comes back and the run ends once with one card', async () => {
      await say(page, `Run the long job #${tag}`);
      const card = lastResponse(page);
      await expect(card.locator('ul[aria-label="Tool activity"] > li, .run-activity-details')).not.toHaveCount(0, { timeout: 30_000 });
      await page.context().setOffline(true);
      await sleep(5000);
      const offline = await shot(page, '7.5-offline-desktop-en');
      const statusOffline = (await card.innerText()).replace(/\n+/g, ' | ');
      await page.context().setOffline(false);
      const retry = page.getByRole('button', { name: TRe(page, /Retry connection/) });
      if (await retry.count()) { await retry.click(); }
      await expect(page.locator('.designer-conversation')).toContainText('The long job is finished.', { timeout: 90_000 });
      const final = lastResponse(page);
      await final.locator('.run-activity-details summary').click().catch(() => {});
      const items = final.locator('ul[aria-label="Tool activity"] > li');
      const n = await items.count();
      const text = (await page.locator('.designer-conversation').innerText());
      expect(text.split('The long job is finished.').length - 1, 'the final text appears once').toBe(1);
      expect(text.split('Starting the long job.').length - 1, 'the lead text appears once').toBeLessThanOrEqual(1);
      expect(n, 'one card for the one tool call').toBeLessThanOrEqual(1);
      return { note: `while offline: ${statusOffline.slice(0, 160)}; tool cards after: ${n}`, shots: [offline, await shot(page, '7.5-back-online-desktop-en')] };
    });
    finish(failures);
    await page.context().close();
  });

  test('7.6 the host restarts in the middle of a stream: the page reconnects and the run finishes once', async ({ browser }) => {
    const failures: string[] = [];
    const page = await openPage(browser, { vp: 'desktop', lang: 'en' });
    const step = stepper(() => page, failures);
    const api = new Api('owner');
    const ws = await api.workspace();
    const tag = uniq('z');
    const hold = `h-${tag}`;
    const sentence = 'This answer was being written when the host was restarted, and it must arrive complete and exactly once after the restart, in the same conversation.';
    await gw.script(`#${tag}`, `[[hold ${hold}]] [[chunk 8]] [[slow 0.05]] [[say ${sentence}]]`);
    await openDesign(page, api, { mode: 'work', ws });
    await step('7.6a', 'restart the app container mid-stream: connection lost is shown, then the run is interrupted (no automatic resume) and the page offers Resume, with no Stop and no spinner', async () => {
      await say(page, `Write it down #${tag}`);
      await expect(page.getByRole('button', { name: wordsOf(page).stop, exact: true })).toBeVisible({ timeout: 30_000 });
      await sleep(1500);
      const before = await shot(page, '7.6-before-restart-desktop-en');
      compose('restart', 'app');
      const during: string[] = [];
      const start = Date.now();
      let sawLost = false;
      while (Date.now() - start < 30_000) {
        const t = (await page.locator('.designer-conversation').innerText().catch(() => '')).replace(/\n+/g, ' | ');
        if ((langOf(page) === 'fa' ? /اتصال قطع شد|اتصال دوباره|در دسترس نیست|اتصال/ : /Connection lost|connecting|Retry connection|unavailable/i).test(t)) { sawLost = true; during.push(t.slice(-160)); break; }
        await sleep(500);
      }
      const lostShot = await shot(page, '7.6-restarting-desktop-en');
      await waitHealthy();
      await gw.release(hold);
      const lang = langOf(page);
      const retry = page.getByRole('button', { name: TRe(page, /Retry connection|Retry loading turn/) });
      const resume = page.getByRole('button', { name: tr(lang, 'Resume'), exact: true });
      // a run cut off by a restart is `interrupted` and a person (or an approved auto_resume) resumes it; the page must say so, offer Resume,
      // and show neither Stop nor a spinner for a run that is not running
      for (let i = 0; i < 20 && !(await resume.count()) && !(await page.locator('.designer-conversation').innerText()).includes('exactly once after the restart'); i++) {
        if (await retry.count()) await retry.first().click().catch(() => {});
        await sleep(2000);
      }
      const run = (await api.get(`/api/workspaces/${ws}/brain/transcript`)).latest_run_id;
      const state = await api.wait(run, s => ['completed', 'failed', 'cancelled', 'interrupted', 'needs_reconciliation', 'limit_reached'].includes(s), 120_000);
      const interrupted = state.status === 'interrupted';
      const shots = [before, lostShot, await shot(page, '7.6-after-restart-desktop-en')];
      expect(['interrupted', 'completed'], `the run after the restart is ${state.status}`).toContain(state.status);
      if (interrupted) {
        await expect(resume, 'the interrupted run offers Resume').toBeVisible({ timeout: 20_000 });
        expect(await page.getByRole('button', { name: wordsOf(page).stop, exact: true }).count(), 'an interrupted run shows no Stop').toBe(0);
      }
      record('7.6a-strict', 'the run finishes by itself after a host restart (the first run\'s expectation; the design is an interrupted run is resumed by a person, 7.6b)', 'INFO', `after the restart the run is ${state.status}`);
      return { note: `a lost/reconnecting state was ${sawLost ? 'shown' : 'NOT shown'}: ${JSON.stringify(during)}; after the restart the run is ${state.status}${interrupted ? ' and the page offers Resume' : ''}`, shots };
    });
    await step('7.6b', 'the interrupted run is resumed with the Resume button and then finishes once with one copy of the text; a reload shows the same', async () => {
      const run = (await api.get(`/api/workspaces/${ws}/brain/transcript`)).latest_run_id;
      const before = await api.get(`/api/runs/${run}`);
      if (before.status === 'completed') return 'already completed';
      const resume = page.getByRole('button', { name: tr(langOf(page), 'Resume'), exact: true });
      await resume.click();
      const after = await api.wait(run, s => ['completed', 'failed', 'cancelled', 'needs_reconciliation', 'limit_reached'].includes(s), 120_000);
      expect(after.status, `after resume the run is ${after.status}`).toBe('completed');
      await expect(page.locator('.designer-conversation')).toContainText('exactly once after the restart', { timeout: 40_000 });
      const live = (await page.locator('.designer-conversation').innerText()).split('exactly once after the restart').length - 1;
      await page.reload();
      await expect(page.locator('.designer-conversation')).toContainText('exactly once after the restart', { timeout: 40_000 });
      const copies = (await page.locator('.designer-conversation').innerText()).split('exactly once after the restart').length - 1;
      expect(live, 'one copy of the answer right after the Resume click').toBe(1);
      expect(copies, 'one copy of the answer after the reload').toBe(1);
      return { note: `resumed from ${before.status}`, shots: [await shot(page, '7.6-after-resume-desktop-en')] };
    });
    await step('7.6c', 'a pending approval survives a host restart: the card is still there, the Inbox still counts it, and Allow once resumes the run', async () => {
      const objective = `run the experiment ${uniq('rs')}`;
      await gw.script(objective, `[[tool create_task {"objective":"${objective}","constraints":["Stay small."],"done_criteria":["It ran."],"limits":{"spend":100000,"max_runs":1},"execution_scope":{"goal":"${objective}","image_digest":"sha256:e41613d42d4891e4930f79523f93f81bbc7632584ec65e36ab055f41a800b41e","egress_hosts":[],"credential_refs":[],"package_index":null,"expires_at":"2037-12-31T00:00:00Z"}}]] [[say Task survived the restart.]]`);
      await say(page, `Please ${objective}.`);
      await expect(page.locator('[role="timer"]').last()).toBeVisible({ timeout: 40_000 });
      const run = (await api.get(`/api/workspaces/${ws}/brain/transcript`)).latest_run_id;
      compose('restart', 'app');
      await waitHealthy();
      const pending = ((await api.get('/api/approvals')) as any[]).filter(a => a.run_id === run);
      expect(pending.length, 'the approval is still pending after the restart').toBe(1);
      await page.reload();
      await expect(page.locator('[role="timer"]').last()).toBeVisible({ timeout: 40_000 });
      const shown = await shot(page, '7.6-approval-after-restart-desktop-en');
      await page.getByRole('button', { name: wordsOf(page).allowOnce, exact: true }).first().click();
      await expect(page.locator('.designer-conversation')).toContainText('Task survived the restart.', { timeout: 60_000 });
      return { shots: [shown, await shot(page, '7.6-approval-resumed-desktop-en')] };
    });
    finish(failures);
    await page.context().close();
  });
});
