// Lane B step 2: Chat <-> Work inside ONE session. The tool list the model is offered stays the same across the
// switch (same names, same order), the part of the request the provider caches is not rewritten, the tools a mode cannot use
// are named in the volatile tail and refused at dispatch, and the person is offered "Switch to Work" by name.
import { expect, test } from '@playwright/test';
import { Api, PROFILES, WORDS, appLogs, finish, gw, lastResponse, openDesign, openPage, say, shot, sleep, stepper, uniq, type GwEntry } from './lib';

const CREATE_TASK = (objective: string) => `[[tool create_task {"objective":"${objective}","constraints":[],"done_criteria":[],"limits":{"spend":1,"max_runs":1}}]]`;

const humanOf = (e: GwEntry) => e.human.split('\n')[0];
async function turn(api: Api, ws: string, input: string) {
  const run = await api.start(ws, input);
  const result = await api.wait(run);
  return { run, result };
}

for (const { vp, lang } of PROFILES) {
  const p = `${vp}-${lang}`;
  const fa = lang === 'fa';
  const W = WORDS[lang];
  test(`2 mode switch in one session ${p}`, async ({ browser }) => {
    const failures: string[] = [];
    const page = await openPage(browser, { vp, lang });
    // UI quick win 4 (review 2026-11-29): Chat | Work is an Advanced-view control, so this journey starts in Advanced view
    await page.addInitScript(() => { const read = Storage.prototype.getItem; Storage.prototype.getItem = function (key: string) {
      const stored = read.call(this, key); return stored === null && typeof key === 'string' && key.startsWith('agentogami:view:') ? 'advanced' : stored; }; });
    const step = stepper(() => page, failures);
    const api = new Api('owner');
    const tag = uniq('m');
    const started = new Date(Date.now() - 2000).toISOString();
    const mark = await gw.total();
    await gw.script(`one-${tag}`, `[[tool research_what_is_built {}]] [[say First turn in Work.]]`);
    await gw.script(`two-${tag}`, `[[say Second turn in Chat.]]`);
    await gw.script(`three-${tag}`, `${CREATE_TASK(`three-${tag}`)} [[say Third turn in Chat tried a task.]]`);
    await gw.script(`four-${tag}`, `[[tool recommend_work {"required_capability":"tasks"}]]`);
    const ws = await openDesign(page, api, { mode: 'work' });
    const toggle = (mode: 'Chat' | 'Work') => page.getByRole('button', { name: mode === 'Chat' ? W.chat : W.work, exact: true });

    await step(`2.1-${p}`, `Work turn, then the Chat button switches the same conversation (${p})`, async () => {
      await say(page, `${fa ? 'نوبت' : 'Turn'} one-${tag}`);
      await expect(page.locator('.designer-conversation')).toContainText('First turn in Work.', { timeout: 40_000 });
      const workShot = await shot(page, `2.1-work-mode-${p}`);
      await toggle('Chat').click();
      await expect(toggle('Chat')).toHaveAttribute('aria-pressed', 'true');
      await expect(toggle('Work')).toHaveAttribute('aria-pressed', 'false');
      const mode = await api.get(`/api/workspaces/${ws}/sessions/brain:${ws}/mode`);
      expect(mode.selected_mode).toBe('chat');
      return { shots: [workShot, await shot(page, `2.1-chat-mode-${p}`)] };
    });

    let workEntry: GwEntry | undefined, chatEntry: GwEntry | undefined;
    await step(`2.2-${p}`, `a Chat turn after a Work turn: same tool list, same order, the cached prefix is not rewritten (${p})`, async () => {
      await say(page, `${fa ? 'نوبت' : 'Turn'} two-${tag}`);
      await expect(page.locator('.designer-conversation')).toContainText('Second turn in Chat.', { timeout: 40_000 });
      const entries = (await gw.since(mark)).filter(e => e.n > 0);
      workEntry = entries.find(e => humanOf(e).includes(`one-${tag}`) && e.kind === 'tool');
      chatEntry = entries.find(e => humanOf(e).includes(`two-${tag}`));
      expect(workEntry, 'the Work request reached the gateway').toBeTruthy();
      expect(chatEntry, 'the Chat request reached the gateway').toBeTruthy();
      expect(chatEntry!.tools, 'Chat offers exactly the Work tool list, in the same order').toEqual(workEntry!.tools);
      expect(chatEntry!.tools_sha).toBe(workEntry!.tools_sha);
      expect(chatEntry!.prefix_common, `the previous request's prefix is intact (first changed: ${chatEntry!.first_changed})`).toBe(chatEntry!.prefix_len);
      expect(chatEntry!.first_changed ?? null).toBeNull();
      expect(chatEntry!.cache.cache_read_input_tokens, 'the Chat call reads the cached prefix').toBeGreaterThan(10_000);
      const logs = appLogs(started);
      const broke = logs.split('\n').filter(l => l.includes('cache.prefix_changed'));
      expect(broke, `cache.prefix_changed logged: ${broke.slice(0, 2).join(' | ')}`).toEqual([]);
      const settled = logs.split('\n').filter(l => l.includes('model call settled'));
      expect(settled.length).toBeGreaterThan(2);
      const hits = settled.map(l => Number(l.match(/hit=([\d.]+)%/)?.[1])).filter(n => !Number.isNaN(n));
      return { note: `tools ${workEntry!.tools.length} in both modes (sha ${workEntry!.tools_sha}); Chat call cache_read ${chatEntry!.cache.cache_read_input_tokens}; hit% of the session's calls ${JSON.stringify(hits)}`,
        shots: [await shot(page, `2.2-after-switch-${p}`)] };
    });

    await step(`2.3-${p}`, `the volatile tail names the tools Chat cannot use; a call to one is refused and the run still ends (${p})`, async () => {
      const body = await gw.body(chatEntry!.n);
      const tail = JSON.stringify(body.messages.at(-1).content);
      expect(tail).toContain('not usable in chat mode');
      for (const name of ['create_task', 'run_code', 'run_in_sandbox']) expect(tail, `the tail names ${name}`).toContain(name);
      const before = await gw.total();
      await say(page, `${fa ? 'نوبت' : 'Turn'} three-${tag}`);
      await expect(page.locator('.designer-conversation')).toContainText('Third turn in Chat tried a task.', { timeout: 40_000 });
      const after = (await gw.since(before)).filter(e => e.n > 0);
      const second = after.find(e => e.has_tool_result && humanOf(e).includes(`three-${tag}`));
      expect(second, 'the model was answered after its refused call').toBeTruthy();
      expect(second!.tools_sha, 'a refused call does not change the tool list').toBe(workEntry!.tools_sha);
      const refusal = JSON.stringify((await gw.body(second!.n)).messages.at(-1).content.filter((b: any) => b.type === 'tool_result'));
      expect(refusal, 'a named reason').toMatch(/not available in this run|could not be authorized/);
      expect(await page.locator('[role="timer"]').count(), 'no approval card was opened for the refused call').toBe(0);
      const visible = await page.locator('body').innerText();
      expect(visible).not.toMatch(/GuardViolation|Traceback|PolicyDenied/);
      return { note: `the model's tool result: ${refusal.slice(0, 160)}`, shots: [await shot(page, `2.3-refused-in-chat-${p}`)] };
    });

    await step(`2.4-${p}`, `recommend_work: the person is offered "Switch to Work and run" with the capability named, original message kept (${p})`, async () => {
      await say(page, `${fa ? 'نوبت' : 'Turn'} four-${tag}`);
      const offer = page.locator('[aria-label="Work needed"]');
      await expect(offer).toBeVisible({ timeout: 40_000 });
      await expect(offer).toContainText(W.offerNeeds);      // what the request needs, in plain words (no raw capability name, 05.24)
      await expect(offer).toContainText(W.kept);
      const offerShot = await shot(page, `2.4-switch-offer-${p}`);
      const priorRuns = (await api.get(`/api/workspaces/${ws}/brain/transcript`)).latest_run_id;
      await gw.script(`four-${tag}`, `[[say Now running in Work.]]`);   // the next model request for the same words is answered in Work
      await offer.getByRole('button', { name: W.switchToWork }).click();
      await expect(toggle('Work')).toHaveAttribute('aria-pressed', 'true', { timeout: 30_000 });
      await expect(page.locator('.designer-conversation')).toContainText('Now running in Work.', { timeout: 40_000 });
      const latest = (await api.get(`/api/workspaces/${ws}/brain/transcript`)).latest_run_id;
      expect(latest, 'a new run was started for the kept message').not.toBe(priorRuns);
      const after = (await gw.since(mark)).filter(e => e.n > 0 && humanOf(e).includes(`four-${tag}`));
      expect(after.length, 'the original words were sent again, unchanged').toBeGreaterThanOrEqual(2);
      return { shots: [offerShot, await shot(page, `2.4-switched-to-work-${p}`)] };
    });

    await step(`2.5-${p}`, `changing mode during an active run asks to stop first; Keep current mode changes nothing; Stop and switch does both (${p})`, async () => {
      const hold = `h-${tag}`;
      await gw.script(`five-${tag}`, `[[hold ${hold}]] [[chunk 7]] [[slow 0.1]] [[say A long answer that is still being written while the person changes their mind about the mode.]]`);
      await say(page, `${fa ? 'نوبت' : 'Turn'} five-${tag}`);
      await expect(page.getByRole('button', { name: W.stop, exact: true })).toBeVisible({ timeout: 30_000 });
      await toggle('Chat').click();
      await expect(page.getByText(W.stopFirst(W.chat))).toBeVisible();
      const prompt = await shot(page, `2.5-stop-before-switch-${p}`);
      await page.getByRole('button', { name: W.keepMode }).click();
      await expect(toggle('Work')).toHaveAttribute('aria-pressed', 'true');
      await expect(page.getByText(W.stopFirst(W.chat))).toHaveCount(0);
      await toggle('Chat').click();
      await page.getByRole('button', { name: W.stopAndSwitch }).first().click();
      await gw.release(hold);
      await expect(toggle('Chat')).toHaveAttribute('aria-pressed', 'true', { timeout: 60_000 });
      const run = (await api.get(`/api/workspaces/${ws}/brain/transcript`)).latest_run_id;
      expect((await api.get(`/api/runs/${run}`)).status).toBe('cancelled');
      return { shots: [prompt, await shot(page, `2.5-switched-after-stop-${p}`)] };
    });

    finish(failures);
    await page.context().close();
  });
}
