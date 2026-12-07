// Lane B step 1: Chat and Work runs through the real UI on the Compose stack, at the four screen profiles.
//   1.1 streaming text (grows, ends exactly as the model said it; ZWNJ, emoji and quotes survive; a planted secret is redacted
//       while the Persian around it is not)         1.2 a quick tool card in Chat   1.3 a slow tool card (run_code in the sandbox)
//   1.4 Stop mid-run, then the composer works again  1.5 approvals in the chat: allow once, deny, request changes
import { expect, test } from '@playwright/test';
import { Api, ENGLISH_STORY, PERSIAN_STORY, PROFILES, WORDS, finish, gw, lastResponse, makeTask, openDesign, openPage, say, shot, sleep, stepper, tr, uniq, UI } from './lib';

const SECRET = 'sk-ant-api03-FAKEFAKEFAKEFAKEFAKEFAKE0123456789abcdef';
const prefixLength = (seen: string, wanted: string) => { let n = 0; while (n < seen.length && n < wanted.length && seen[n] === wanted[n]) n++; return n; };
const RAW_ID = /\b(ws_[0-9a-f]{12}|run_[0-9a-f]{32}|task_[0-9a-f]{16,}|[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})\b/;

for (const { vp, lang } of PROFILES) {
  const p = `${vp}-${lang}`;
  const fa = lang === 'fa';
  const W = WORDS[lang];          // the Studio's own words in this profile's language
  test.describe(`runs ${p}`, () => {

    test(`1.1 streaming text and 1.2 a quick tool card (Chat) ${p}`, async ({ browser }) => {
      const failures: string[] = [];
      const page = await openPage(browser, { vp, lang });
      const step = stepper(() => page, failures);
      const api = new Api('owner');
      const tag = uniq('s');
      const story = (fa ? PERSIAN_STORY : ENGLISH_STORY) + ' ' + (fa ? 'پایان' : 'The end.');
      await gw.script(`#${tag}`, `[[chunk 7]] [[slow 0.1]] [[say ${story}]]`);
      const ws = await openDesign(page, api, { mode: 'chat' });
      await step(`1.1a-${p}`, `Chat run streams text that grows and ends as said (${p})`, async () => {
        await say(page, (fa ? 'لطفاً یک داستان بگو' : 'Please tell me a story') + ` #${tag}`);
        const wanted = story;
        const card = lastResponse(page);
        await expect(card).toBeVisible();
        const seen: number[] = [];
        let midShot = '';
        const end = Date.now() + 40_000;
        while (Date.now() < end) {
          const text = await card.innerText();
          const start = text.indexOf(wanted.slice(0, 10));
          if (start >= 0) seen.push(prefixLength(text.slice(start), wanted));
          if (!midShot && seen.length >= 3 && seen.at(-1)! > 20) midShot = await shot(page, `1.1-stream-mid-${p}`);
          if (W.ended.test(text) && !text.trim().endsWith(W.stop)) break;
          await sleep(200);
        }
        const distinct = [...new Set(seen)];
        expect(distinct.length, `distinct streamed lengths ${JSON.stringify(distinct)}`).toBeGreaterThanOrEqual(3);
        expect(seen, `the streamed text never shrinks: ${JSON.stringify(seen)}`).toEqual([...seen].sort((a, b) => a - b));
        await expect(page.locator('.designer-conversation')).toContainText(fa ? 'پایان' : 'The end.');
        const final = await page.locator('.designer-conversation').innerText();
        const zwnj = (wanted.match(/‌/g) ?? []).length;
        expect((final.match(/‌/g) ?? []).length, 'every ZWNJ of the answer is still there').toBeGreaterThanOrEqual(zwnj);
        expect(final).toContain('☕🙂');
        expect(final).toContain(fa ? 'روزی روزگاری کافه‌ای کوچک' : 'Once upon a time there was a small cafe');
        return { note: `distinct lengths ${distinct.length}, last ${distinct.at(-1)} of ${wanted.length}`, shots: [midShot, await shot(page, `1.1-stream-final-${p}`)].filter(Boolean) };
      });
      let secretVisible = '';
      let secretShots: string[] = [];
      await step(`1.1e-${p}`, `the Persian/English words around a redacted key stay intact: ZWNJ, digits and the sentence (${p})`, async () => {
        const tagk = uniq('k');
        const text = (fa ? 'این جمله فارسی با نیم‌فاصله و کلید ' : 'This sentence has to be long enough to pass the hold back, then the key ') + SECRET + (fa ? ' و ادامهٔ جمله برای خالی شدن بافر پایان می‌یابد.' : ' and then more words so that the buffer is flushed at the end.');
        await gw.script(`#${tagk}`, `[[chunk 9]] [[slow 0.04]] [[say ${text}]]`);
        await say(page, (fa ? 'یک کلید نشان بده' : 'Show me a key') + ` #${tagk}`);
        await expect(page.locator('.designer-conversation')).toContainText(fa ? 'پایان می‌یابد.' : 'flushed at the end.', { timeout: 40_000 });
        await sleep(800);
        const visible = await page.locator('.designer-conversation').innerText();
        const run = (await api.get(`/api/workspaces/${ws}/brain/transcript`)).latest_run_id;
        const result = JSON.stringify(await api.get(`/api/runs/${run}`));
        const wsResult = JSON.stringify(await api.get(`/api/workspaces/${ws}/brain/runs/${run}`));
        secretShots = [await shot(page, `1.1-secret-${p}`)];
        secretVisible = [visible.includes('FAKEFAKE') && 'the page', result.includes('FAKEFAKE') && 'GET /api/runs/{id}', wsResult.includes('FAKEFAKE') && 'GET /api/workspaces/{ws}/brain/runs/{id}'].filter(Boolean).join(', ');
        expect(visible).toContain(fa ? 'این جمله فارسی با نیم‌فاصله' : 'This sentence has to be long enough');
        if (fa) expect((visible.match(/\u200c/g) ?? []).length, 'ZWNJ of the Persian sentence survived').toBeGreaterThanOrEqual(2);
        return { shots: secretShots };
      });
      await step(`1.1d-${p}`, `a secret-shaped string in the model's answer is redacted everywhere a person can see it (${p})`, async () => {
        expect(secretVisible, `the secret-shaped string is visible in: ${secretVisible}`).toBe('');
        return { shots: secretShots };
      });
      await step(`1.1b-${p}`, `no raw workspace, run or task ID in the visible words (${p})`, async () => {
        const body = await page.locator('body').innerText();
        expect(body).not.toMatch(RAW_ID);
        for (const bad of ['BUILD DIRTY', 'LEDGER UNAVAILABLE', '§', 'dev spec', 'you said it']) expect(body).not.toContain(bad);
      });
      await step(`1.1c-${p}`, `direction and language of the answer (${p})`, async () => {
        const info = await lastResponse(page).evaluate(el => {
          const text = Array.from(el.querySelectorAll('p, div')).filter(n => (n.textContent ?? '').includes('Once upon') || (n.textContent ?? '').includes('روزی')).pop() as HTMLElement | undefined;
          const cs = text ? getComputedStyle(text) : null;
          return { dir: text?.getAttribute('dir') ?? null, direction: cs?.direction ?? null, align: cs?.textAlign ?? null, rootDir: document.documentElement.dir, rootLang: document.documentElement.lang };
        });
        // the page scope: a Persian Studio is right to left; a Persian answer inside an English Studio is not forced to it
        return JSON.stringify(info);
      });

      const quick = uniq('q');
      await gw.script(`#${quick}`, `[[lead ${fa ? 'یادداشت می‌کنم.' : 'Noting that down.'}]] [[tool research_what_is_built {}]] [[say ${fa ? 'ثبت شد. چه چیزی نباید بگوید؟' : 'Noted. What should it never say?'}]]`);
      await step(`1.2-${p}`, `a quick tool call shows one card, done, no duplicate (${p})`, async () => {
        await say(page, (fa ? 'چه چیزی ساخته می‌شود؟' : 'What can you build?') + ` #${quick}`);
        await expect(page.locator('.designer-conversation')).toContainText(fa ? 'ثبت شد' : 'Noted. What should it never say?', { timeout: 30_000 });
        const card = lastResponse(page);
        await expect(card.locator('.run-activity-details')).toHaveCount(1);
        await card.locator('.run-activity-details summary').click();
        const items = card.locator('ul[aria-label="Tool activity"] > li');
        await expect(items).toHaveCount(1);
        await expect(items.first()).toContainText(W.done);
        return { shots: [await shot(page, `1.2-quick-card-${p}`)] };
      });
      finish(failures);
      await page.context().close();
    });

    test(`1.3 a slow tool card in the sandbox ${p}`, async ({ browser }) => {
      const failures: string[] = [];
      const page = await openPage(browser, { vp, lang });
      const step = stepper(() => page, failures);
      const api = new Api('owner');
      const tag = uniq('t');
      const ws = await api.workspace();
      const task = await makeTask(api, ws, tag);
      await gw.script(`#${tag}`, `[[lead ${fa ? 'اجرا می‌کنم.' : 'Running it now.'}]] [[tool run_code {"task":"${task}","code":"import time\\ntime.sleep(5)\\nprint('hello from the sandbox')"}]] [[say ${fa ? 'اسکریپت تمام شد.' : 'The script finished.'}]]`);
      await openDesign(page, api, { mode: 'work', ws });
      await step(`1.3a-${p}`, `a running tool shows one in-progress card with an elapsed timer, then done (${p})`, async () => {
        await say(page, (fa ? 'لطفاً کد را اجرا کن' : 'Please run the code') + ` #${tag}`);
        const card = lastResponse(page);
        const status = card.locator('p[aria-label="Run activity"]');
        await expect(status).toContainText(W.elapsed, { timeout: 30_000 });
        const items = card.locator('ul[aria-label="Tool activity"] > li');
        await expect(items).toHaveCount(1, { timeout: 30_000 });
        await card.locator('.run-activity-details summary').click();
        await expect(items.first()).toContainText(W.inProgress);
        const runningShot = await shot(page, `1.3-tool-running-${p}`);
        const t1 = await items.first().innerText();
        await sleep(1500);
        const t2 = await items.first().innerText();
        expect(t2, 'the elapsed timer moves while the tool runs').not.toBe(t1);
        await expect(page.locator('.designer-conversation')).toContainText(fa ? 'اسکریپت تمام شد.' : 'The script finished.', { timeout: 60_000 });
        await expect(items).toHaveCount(1);
        await expect(items.first()).toContainText(W.done);
        const doneText = await items.first().innerText();
        expect(doneText).toMatch(W.doneTimed);
        return { note: `running: ${JSON.stringify(t1)} -> ${JSON.stringify(t2)}; done: ${JSON.stringify(doneText)}`, shots: [runningShot, await shot(page, `1.3-tool-done-${p}`)] };
      });
      finish(failures);
      await page.context().close();
    });

    test(`1.4 stop mid-run and carry on ${p}`, async ({ browser }) => {
      const failures: string[] = [];
      const page = await openPage(browser, { vp, lang });
      const step = stepper(() => page, failures);
      const api = new Api('owner');
      const tag = uniq('c');
      const hold = `h-${tag}`;
      await gw.script(`#${tag}`, `[[hold ${hold}]] [[chunk 7]] [[slow 0.1]] [[say ${ENGLISH_STORY}]]`);
      const ws = await openDesign(page, api, { mode: 'work' });
      await step(`1.4a-${p}`, `Stop ends a run that is mid-stream: Stopping, then Stopped by you, saved as cancelled (${p})`, async () => {
        await say(page, (fa ? 'یک داستان طولانی بگو' : 'Tell me a long story') + ` #${tag}`);
        const stop = page.getByRole('button', { name: W.stop, exact: true });
        await expect(stop).toBeVisible({ timeout: 30_000 });
        await sleep(1500);
        const before = await shot(page, `1.4-before-stop-${p}`);
        await stop.click();
        await expect(lastResponse(page)).toContainText(W.stoppingOrStopped, { timeout: 30_000 });
        const during = await shot(page, `1.4-stopping-${p}`);
        await gw.release(hold);
        await expect(lastResponse(page)).toContainText(W.stoppedByYou, { timeout: 60_000 });
        const run = (await api.get(`/api/workspaces/${ws}/brain/transcript`)).latest_run_id;
        const state = await api.get(`/api/runs/${run}`);
        expect(state.status).toBe('cancelled');
        await expect(page.getByRole('button', { name: W.stop, exact: true })).toHaveCount(0);
        return { note: `saved status ${state.status}`, shots: [before, during, await shot(page, `1.4-stopped-${p}`)] };
      });
      await step(`1.4b-${p}`, `the composer works again after a stop (${p})`, async () => {
        await say(page, (fa ? 'سلام دوباره' : 'Hello again') + ` #${uniq('n')}`);
        await expect(page.locator('.designer-conversation')).toContainText('Offline reply to:', { timeout: 40_000 });
        await expect(lastResponse(page)).toContainText(W.done);
        return { shots: [await shot(page, `1.4-after-stop-${p}`)] };
      });
      finish(failures);
      await page.context().close();
    });

    test(`1.5 approvals in the chat ${p}`, async ({ browser }) => {
      const failures: string[] = [];
      const page = await openPage(browser, { vp, lang });
      const step = stepper(() => page, failures);
      const api = new Api('owner');
      const ws = await api.workspace();
      await openDesign(page, api, { mode: 'work', ws });
      let waitingStatus = '', waitingStatusLater = '', cardHeading = '';
      const ask = async (tag: string, text: string) => {
        const objective = `run the experiment ${tag}`;
        await gw.script(objective, `[[tool create_task {"objective":"${objective}","constraints":["Stay small."],"done_criteria":["It ran."],"limits":{"spend":100000,"max_runs":1},"execution_scope":{"goal":"${objective}","image_digest":"sha256:e41613d42d4891e4930f79523f93f81bbc7632584ec65e36ab055f41a800b41e","egress_hosts":[],"credential_refs":[],"package_index":null,"expires_at":"2037-12-31T00:00:00Z"}}]] [[say Finished with the task step.]]`);
        await say(page, text);
        const card = page.locator('[aria-label]').filter({ has: page.locator('[role="timer"]') }).last();
        await expect(page.locator('[role="timer"]').last()).toBeVisible({ timeout: 40_000 });
        return card;
      };
      await step(`1.5a-${p}`, `a gated tool opens an approval card with a countdown; Allow once resumes the run (${p})`, async () => {
        const tag = uniq('a');
        await ask(tag, `${fa ? 'لطفاً' : 'Please'} run the experiment ${tag}.`);
        await expect(page.locator('[role="timer"]').last()).toContainText(W.expires);
        const pending = await shot(page, `1.5-approval-pending-${p}`);
        const dirAttr = await page.locator('[role="timer"]').last().evaluate(el => (el.closest('[dir]') as HTMLElement | null)?.getAttribute('dir') ?? null);
        const label = await lastResponse(page).locator('h3').first().innerText().catch(() => '');
        // what the person is told about the thing they are approving: the card's own heading must say more than "this action"
        waitingStatus = await lastResponse(page).locator('p[aria-label="Run activity"]').innerText();
        await sleep(2200);
        waitingStatusLater = await lastResponse(page).locator('p[aria-label="Run activity"]').innerText();
        await page.getByRole('button', { name: W.allowOnce, exact: true }).first().click();
        await expect(page.locator('.designer-conversation')).toContainText('Finished with the task step.', { timeout: 60_000 });
        cardHeading = label;
        return { note: `card dir=${dirAttr}; heading ${JSON.stringify(label)}`, shots: [pending, await shot(page, `1.5-approval-allowed-${p}`)] };
      });
      await step(`1.5a1-${p}`, `while the run waits for an approval the working line says so and its timer pauses (05.13) (${p})`, async () => {
        expect(waitingStatus, `the working line while an approval is pending: ${JSON.stringify(waitingStatus)}`).toMatch(W.waiting);
        const before = waitingStatus.match(/· (.*)$/)?.[1];
        const after = waitingStatusLater.match(/· (.*)$/)?.[1];
        expect(after, `the elapsed time while waiting moved from ${before} to ${after}`).toBe(before);
      });
      await step(`1.5a2-${p}`, `the approval card tells the person what they are approving, not just "this action" (${p})`, async () => {
        expect(cardHeading.trim().toLowerCase(), `the card heading is ${JSON.stringify(cardHeading)}`).not.toMatch(/^(this action)?$/);
      });
      await step(`1.5b-${p}`, `Deny refuses the call, tells the model, and the run still ends cleanly (${p})`, async () => {
        const tag = uniq('d');
        await ask(tag, `${fa ? 'لطفاً' : 'Please'} run the experiment ${tag}.`);
        await expect(page.locator('[role="timer"]').last()).toBeVisible();
        await page.getByRole('button', { name: W.deny, exact: true }).first().click();
        await expect(page.locator('.designer-conversation')).toContainText('Finished with the task step.', { timeout: 60_000 });
        const transcript = await api.get(`/api/workspaces/${ws}/brain/transcript`);
        const run = await api.wait(transcript.latest_run_id);
        expect(run.status).toBe('completed');
        return { shots: [await shot(page, `1.5-approval-denied-${p}`)] };
      });
      await step(`1.5c-${p}`, `Request changes keeps the note in the composer and ends the call (${p})`, async () => {
        const tag = uniq('r');
        await ask(tag, `${fa ? 'لطفاً' : 'Please'} run the experiment ${tag}.`);
        await expect(page.locator('[role="timer"]').last()).toBeVisible();
        await page.getByRole('button', { name: W.requestChanges, exact: true }).first().click();
        const noteBox = page.locator('textarea[maxlength="500"]');
        await noteBox.fill(fa ? 'لطفاً کوچک‌تر کن' : 'Please make it smaller');
        await shot(page, `1.5-approval-changes-form-${p}`);
        await page.getByRole('button', { name: W.sendChanges, exact: true }).click();
        await expect(page.getByLabel('Message your designer')).toHaveValue(fa ? 'لطفاً کوچک‌تر کن' : 'Please make it smaller', { timeout: 30_000 });
        return { shots: [await shot(page, `1.5-approval-changes-sent-${p}`)] };
      });
      await step(`1.5d-${p}`, `Escape closes the card without deciding, and Reopen brings it back (${p})`, async () => {
        const tag = uniq('e');
        await ask(tag, `${fa ? 'لطفاً' : 'Please'} run the experiment ${tag}.`);
        await expect(page.locator('[role="timer"]').last()).toBeVisible();
        const run = (await api.get(`/api/workspaces/${ws}/brain/transcript`)).latest_run_id;
        await page.getByRole('button', { name: W.allowOnce, exact: true }).first().focus();
        await page.keyboard.press('Escape');
        const state = await api.get(`/api/runs/${run}`);
        expect(state.status, 'closing the card decides nothing').toBe('waiting_approval');
        const closed = await shot(page, `1.5-approval-closed-${p}`);
        // finish it through the API so the next steps start clean
        for (const a of (await api.get('/api/approvals')).filter((x: any) => x.run_id === run)) await api.post(`/api/approvals/${a.approval_id}`, { decision: 'deny', revision: a.revision });
        await api.wait(run);
        return { shots: [closed] };
      });
      await step(`1.5e-${p}`, `two windows on one approval: a connected second window loses the decided card by itself; one with a stale card gets "This approval changed" and nothing runs twice (${p})`, async () => {
        const tag = uniq('x');
        await ask(tag, `${fa ? 'لطفاً' : 'Please'} run the experiment ${tag}.`);
        await expect(page.locator('[role="timer"]').last()).toBeVisible();
        const run = (await api.get(`/api/workspaces/${ws}/brain/transcript`)).latest_run_id;
        const open2 = async () => {
          const w = await openPage(browser, { vp, lang });
          await w.goto(`${UI}/workspaces/${ws}/agent/design`);
          await expect(w.locator('[role="timer"]').last()).toBeVisible({ timeout: 30_000 });
          return w;
        };
        const stale = await open2();       // its reads are cut below: it keeps the card it has, as a window on a bad connection does
        const live = await open2();        // stays connected
        const reads = (u: URL) => /\/api\/(runs\/|approvals(\?|$)|workspaces\/[^/]+\/brain\/|inbox)/.test(u.pathname + u.search);
        await stale.route(reads, r => (r.request().method() === 'GET' ? r.abort() : r.continue()));
        await sleep(500);
        await page.getByRole('button', { name: W.deny, exact: true }).first().click();
        await expect(page.locator('.designer-conversation')).toContainText('Finished with the task step.', { timeout: 60_000 });
        await expect(live.getByRole('button', { name: W.allowOnce, exact: true }), 'a connected window loses the decided card by itself').toHaveCount(0, { timeout: 30_000 });
        const liveShot = await shot(live, `1.5-approval-second-window-live-${p}`);
        await stale.getByRole('button', { name: W.allowOnce, exact: true }).first().click();
        const msg = stale.getByText(tr(lang, 'This approval changed. Refresh to review its current state.')).first();
        await expect(msg, 'the stale window says the approval changed').toBeVisible({ timeout: 20_000 });
        const text = await msg.innerText();
        const shots = [liveShot, await shot(stale, `1.5-approval-stale-second-window-${p}`)];
        await stale.unroute(reads);
        await stale.getByRole('button', { name: tr(lang, 'Refresh approval'), exact: true }).click();
        await expect(stale.getByRole('button', { name: W.allowOnce, exact: true }), 'Refresh approval drops the decided card').toHaveCount(0, { timeout: 20_000 });
        const pending = ((await api.get('/api/approvals')) as any[]).filter(a => a.run_id === run);
        await stale.context().close(); await live.context().close();
        expect(pending.length, 'no approval is left pending and none ran twice').toBe(0);
        return { note: `stale window: ${JSON.stringify(text)}`, shots };
      });
      finish(failures);
      await page.context().close();
    });
  });
}
