// Lane B (rerun): a task the model made with create_task and the client approved RUNS to the end. Before the fix every such task's
// own run failed closed with VolatileStateFailed (the brain's workspace layer found no workspace in a task session). The task's
// session is `task_session_<task id>`; its runs are read from the host's own database (read only, the e2e-b Postgres container).
import { expect, test } from '@playwright/test';
import { execFileSync } from 'node:child_process';
import { Api, PROFILES, finish, makeTask, openDesign, openPage, shot, sleep, stepper, uniq, type Who } from './lib';

const psql = (sql: string) => execFileSync('docker', ['exec', 'e2e-b-postgres-1', 'psql', '-U', 'agentogami', '-d', 'agentogami', '-At', '-F', '|', '-c', sql], { encoding: 'utf8' }).trim();

// A person may hold two ACTIVE tasks at a time and a scripted task never ends itself (a real task's brain closes it), so every started task keeps a
// slot: two persons nobody else uses (b1, c12), two tasks each, one per profile. After that their further tasks wait, as they should.
for (const [i, { vp, lang }] of PROFILES.entries()) {
  const p = `${vp}-${lang}`;
  const who = (i < 2 ? 'b1' : 'c12') as Who;
  test(`1.8 a task the model created runs to the end ${p}`, async ({ browser }) => {
    const failures: string[] = [];
    const page = await openPage(browser, { vp, lang, who });
    const step = stepper(() => page, failures);
    const api = new Api(who);
    const ws = await api.workspace();
    await step(`1.8a-${p}`, `a model-made create_task, approved: the task's own run completes (it used to fail with VolatileStateFailed) (${p})`, async () => {
      const task = await makeTask(api, ws, uniq('tr'));
      expect(task).toMatch(/^task_[0-9a-f]{64}$/);
      const session = `task_session_${task}`;
      let rows: string[] = [];
      const end = Date.now() + 90_000;
      while (Date.now() < end) {
        rows = psql(`select run_id, status, coalesce(stop_reason,''), coalesce(result::text,'') from runs where session_id = '${session}' order by created_at`).split('\n').filter(Boolean);
        if (rows.length && rows.every(r => ['completed', 'failed', 'cancelled', 'limit_reached'].includes(r.split('|')[1]))) break;
        await sleep(1000);
      }
      const near = psql(`select substr(session_id,1,30) || ' ' || status from runs where session_id like 'task_session_%' order by created_at desc limit 3`).replace(/\n/g, ' ; ');
      expect(rows.length, `the approved task ${task} started a run of its own (latest task sessions: ${near})`).toBeGreaterThan(0);
      const bad = rows.filter(r => r.split('|')[1] !== 'completed' || /VolatileStateFailed/.test(r));
      expect(bad, `task runs that did not complete: ${bad.join(' // ').slice(0, 400)}`).toEqual([]);
      await openDesign(page, api, { mode: 'work', ws });
      await expect(page.locator('.designer-conversation')).toContainText('Task ready.', { timeout: 30_000 });
      return { note: `${rows.length} run(s) of the task session, all ${[...new Set(rows.map(r => r.split('|')[1]))].join('/')}`, shots: [await shot(page, `1.8-task-run-${p}`)] };
    });
    finish(failures);
    await page.context().close();
  });
}
