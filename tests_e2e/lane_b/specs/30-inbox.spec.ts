// Lane B step 1 (Inbox half): approvals across the person's agents in the Inbox (05.28): agent names, plain description, the
// countdown, the count in the top bar and the phone bar, deciding from the Inbox, the run link, and nothing of anyone else's.
import { expect, test } from '@playwright/test';
import { Api, PROFILES, SANDBOX_DIGEST, WORDS, UI, finish, gw, openPage, shot, sleep, stepper, uniq } from './lib';

const askForTask = (tag: string) => `[[tool create_task {"objective":"run the experiment ${tag}","constraints":["Stay small."],"done_criteria":["It ran."],"limits":{"spend":100000,"max_runs":1},`
  + `"execution_scope":{"goal":"run the experiment ${tag}","image_digest":"${SANDBOX_DIGEST}","egress_hosts":[],"credential_refs":[],"package_index":null,"expires_at":"2037-12-31T00:00:00Z"}}]] [[say Inbox task ${tag} finished.]]`;

for (const { vp, lang } of PROFILES) {
  const p = `${vp}-${lang}`;
  const fa = lang === 'fa';
  const W = WORDS[lang];
  test(`1.6 approvals in the Inbox ${p}`, async ({ browser }) => {
    const failures: string[] = [];
    const second = new Api('second');
    const owner = new Api('owner');
    const page = await openPage(browser, { vp, lang, who: 'second' });
    const step = stepper(() => page, failures);
    const tag = uniq('i');
    const names = [fa ? 'دستیار کافه در آبی' : `Blue Door helper ${tag.slice(-3)}`, fa ? 'پاسخگوی بازگشت کالا' : `Returns desk ${tag.slice(-3)}`];
    const runs: string[] = [];
    // settle whatever an earlier test of this user left pending so the counts below are exact
    for (const a of (await second.get('/api/approvals')) as any[]) await second.post(`/api/approvals/${a.approval_id}`, { decision: 'deny', revision: a.revision });
    for (const [i, name] of names.entries()) {
      const ws = await second.workspace();
      await second.put(`/api/workspaces/${ws}/name`, { name });
      await second.mode(ws, 'work');
      const t = `${tag}${i}`;
      await gw.script(`run the experiment ${t}`, askForTask(t));
      runs.push(await second.start(ws, `Please run the experiment ${t}.`, 'work'));
    }
    for (const r of runs) await second.wait(r, s => s === 'waiting_approval');

    await step(`1.6a-${p}`, `the Inbox lists each pending approval with the agent's name, a plain label, a countdown, and the count shows in the bar (${p})`, async () => {
      await page.goto(`${UI}/inbox`);
      const list = page.locator('.shell-inbox-list > li');
      await expect(list).toHaveCount(2, { timeout: 30_000 });
      for (const name of names) await expect(page.locator('.shell-inbox-list')).toContainText(name);
      await expect(list.first()).toContainText(W.inboxApproval);
      await expect(list.first()).toContainText(W.expires);
      const bar = page.getByRole('link', { name: W.inboxLink(2) });
      await expect(bar.first()).toBeVisible();
      const body = await page.locator('body').innerText();
      expect(body).not.toMatch(/\b(ws_[0-9a-f]{12}|run_[0-9a-f]{32})\b/);
      return { note: `description line: ${JSON.stringify((await list.first().locator('p').first().innerText()))}`, shots: [await shot(page, `1.6-inbox-two-pending-${p}`)] };
    });

    await step(`1.6b-${p}`, `Review action opens the same approval card; Allow once runs the agent and the entry leaves the list (${p})`, async () => {
      await page.locator('.shell-inbox-list > li').first().getByRole('button', { name: W.reviewAction }).click();
      const dialog = page.getByRole('dialog');
      await expect(dialog).toBeVisible();
      await expect(dialog.locator('[role="timer"]')).toContainText(W.expires);
      const open = await shot(page, `1.6-inbox-review-dialog-${p}`);
      await dialog.getByRole('button', { name: W.allowOnce, exact: true }).click();
      await expect(dialog).toContainText(W.allowedLine, { timeout: 30_000 });
      const acknowledged = await shot(page, `1.6-inbox-decision-acknowledged-${p}`);
      await dialog.getByRole('button', { name: W.closeReview }).click();
      await expect(page.locator('.shell-inbox-list > li')).toHaveCount(1, { timeout: 30_000 });
      const done = await second.wait(runs[0]);
      expect(done.status).toBe('completed');
      return { shots: [open, acknowledged, await shot(page, `1.6-inbox-after-allow-${p}`)] };
    });

    await step(`1.6c-${p}`, `Open run goes to that run's saved conversation, not a raw page (${p})`, async () => {
      await page.getByRole('link', { name: W.openRun }).first().click();
      await expect(page).toHaveURL(/\/agents\/conversation\?run=/);
      await sleep(1500);
      const body = await page.locator('body').innerText();
      expect(body).not.toMatch(/Turn is unavailable|Traceback|undefined/);
      const s = await shot(page, `1.6-inbox-open-run-${p}`);
      await page.goBack();
      return { shots: [s] };
    });

    await step(`1.6d-${p}`, `a person of another company sees none of these approvals; a colleague who may review them sees them without the agent's name or link (${p})`, async () => {
      const outsider = new Api('outsider');
      const seenByOutsider = JSON.stringify(await outsider.get('/api/inbox'));
      for (const r of runs) expect(seenByOutsider, 'another company must see nothing of these runs').not.toContain(r);
      const colleague = JSON.stringify(await owner.get('/api/inbox'));
      const rows = (JSON.parse(colleague).approvals as any[]).filter(a => runs.includes(a.approval.run_id));
      for (const row of rows) { expect(row.workspace_id, 'no link to another person\'s agent').toBeNull(); expect(row.agent_name).toBe('Agent'); }
      for (const a of (await second.get('/api/approvals')) as any[]) await second.post(`/api/approvals/${a.approval_id}`, { decision: 'deny', revision: a.revision });
      await page.reload();
      await expect(page.getByText(W.inboxEmpty)).toBeVisible({ timeout: 30_000 });
      return { note: `a colleague with the reviewer role (owner) sees ${rows.length} of the other person's pending approval(s), each as "Agent" with no workspace link, and with the tool arguments in the payload`,
        shots: [await shot(page, `1.6-inbox-empty-${p}`)] };
    });

    finish(failures);
    await page.context().close();
  });
}
