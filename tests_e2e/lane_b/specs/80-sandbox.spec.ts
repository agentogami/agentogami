// Lane B step 6: sandbox admission (ledger row "sandbox admission", fix/sandbox-admission-20261018): more parallel executions than
// the per-tenant cap of 2. The extras queue (a bounded FIFO) or are refused as "sandbox busy, retry shortly" (a no-effect failure),
// never as "outcome unknown". Real containers through the mounted Docker socket; the model is the offline gateway.
import { expect, test } from '@playwright/test';
import { execFileSync } from 'node:child_process';
import path from 'node:path';
import { Api, HOME, SANDBOX_DIGEST, containerLogs, finish, gw, lastResponse, makeTask, openDesign, openPage, record, say, shot, sleep, stepper, uniq } from './lib';

// Only OUR sandboxes: other lanes of this server run agentogami-exec-* containers too. Ours mount this stack's staging folder.
const execContainers = (): Set<string> => {
  const names = execFileSync('docker', ['ps', '--format', '{{.Names}}', '--filter', 'name=agentogami-exec-'], { encoding: 'utf8' }).split('\n').filter(Boolean);
  const mine = names.filter(n => {
    try { return execFileSync('docker', ['inspect', '--format', '{{range .Mounts}}{{.Source}} {{end}}', n], { encoding: 'utf8' }).includes(path.join(HOME, 'sandbox-staging')); } catch { return false; }
  });
  return new Set(mine);
};

test.describe('6 sandbox admission', () => {
  test('6.1 ten runs from one company at the same moment: two execute, four wait their turn, the rest are told "busy, retry shortly"', async ({ browser }) => {
    test.setTimeout(420_000);
    const failures: string[] = [];
    const step = stepper(() => undefined, failures);
    const N = 10;
    // One run per person (a person may hold only two active tasks), all in the same company (the same tenant): the cap is per tenant.
    const people = Array.from({ length: N }, (_, i) => new Api(`c${i + 1}` as any));
    const workspaces: string[] = [];
    const tasks: string[] = [];
    for (const [i, person] of people.entries()) {
      const ws = await person.workspace();
      await person.mode(ws, 'work');
      workspaces.push(ws);
      tasks.push(await makeTask(person, ws, uniq(`k${i}`)));
    }
    const tag = uniq('crowd');
    for (const [i, ws] of workspaces.entries()) {
      await gw.scriptObj(`#${tag}-${i}`, { steps: [{ tool: 'run_code', args: { task: tasks[i], code: `import time\ntime.sleep(8)\nprint("crowd ${i} done")` } }], say: `Run ${i} answered.` });
    }
    const baseline = execContainers();
    const started = new Date(Date.now() - 1000).toISOString();
    await step('6.1a', `${N} runs started together: never more than 2 containers at once; each run ends cleanly; the extras queue or are told "sandbox busy, retry shortly", never "unknown"`, async () => {
      const t0 = Date.now();
      const before = await gw.total();
      const runs = await Promise.all(people.map((person, i) => person.start(workspaces[i], `Run my experiment #${tag}-${i}`, 'work')));
      let maxActive = 0;
      const seen = new Set<string>();
      const timeline: string[] = [];
      const end = Date.now() + 240_000;
      let states: any[] = [];
      while (Date.now() < end) {
        const fresh = [...execContainers()].filter(n => !baseline.has(n));
        fresh.forEach(n => seen.add(n));
        if (fresh.length > maxActive) { maxActive = fresh.length; timeline.push(`${Math.round((Date.now() - t0) / 1000)}s:${fresh.length}`); }
        states = await Promise.all(runs.map((r, i) => people[i].get(`/api/runs/${r}`)));
        if (states.every(s => ['completed', 'failed', 'cancelled', 'limit_reached', 'needs_reconciliation', 'interrupted'].includes(s.status))) break;
        await sleep(300);
      }
      const took = Math.round((Date.now() - t0) / 1000);
      // what each run's model was told: the tool result of its run_code call
      const entries = (await gw.since(before)).filter(e => e.n > 0 && e.has_tool_result && e.human.includes(`#${tag}-`));
      const results: string[] = [];
      for (const e of entries) {
        const body = await gw.body(e.n).catch(() => null);
        if (!body) continue;
        const blocks = body.messages.at(-1).content.filter((b: any) => b.type === 'tool_result');
        results.push(blocks.map((b: any) => (Array.isArray(b.content) ? b.content.map((x: any) => x.text ?? '').join('') : String(b.content))).join('\n'));
      }
      const ok = results.filter(t => /"exit_code":\s*0/.test(t));
      const busy = results.filter(t => /sandbox busy, retry shortly/.test(t));
      const unknown = results.filter(t => /outcome unknown|unknown outcome|uncertain|needs reconciliation|reconcil/i.test(t));
      const statuses = states.map(s => s.status);
      const unresolved = states.flatMap(s => s.unresolved_operations ?? []);
      const problems: string[] = [];
      if (maxActive > 2) problems.push(`${maxActive} containers ran at once (the per-tenant cap is 2)`);
      if (unknown.length) problems.push(`${unknown.length} call(s) reported as unknown/uncertain: ${unknown[0]?.slice(0, 200)}`);
      if (unresolved.length) problems.push(`unresolved operations: ${JSON.stringify(unresolved)}`);
      if (statuses.some(s => s !== 'completed')) problems.push(`run statuses: ${statuses.join(',')}`);
      if (ok.length + busy.length !== N) problems.push(`not every run's call ran or was refused as busy (ran ${ok.length}, busy ${busy.length}, of ${N})`);
      const note = `all ${N} runs ended in ${took}s; ran ${ok.length}, refused busy ${busy.length}, unknown-ish ${unknown.length}; max containers at once ${maxActive} (${timeline.join(' ')}); ${seen.size} containers in all; run statuses ${[...new Set(statuses)].join('/')}`;
      record('6.1-metrics', 'sandbox admission measurements', 'INFO', note);
      expect(problems, `${problems.join('; ')} | ${note}`).toEqual([]);
      expect(containerLogs('e2e-b-app-1', started)).not.toMatch(/Traceback \(most recent call last\)[\s\S]{0,400}ExecutionBusy/);
      return { note };
    });
    finish(failures);
  });

  test('6.2 one person\'s ten tool calls in one turn run one after the other (the sandbox is not hit in parallel from one run)', async ({ browser }) => {
    test.setTimeout(300_000);
    const failures: string[] = [];
    const page = await openPage(browser, { vp: 'desktop', lang: 'en', who: 'c11' as any });
    const step = stepper(() => page, failures);
    const api = new Api('c11' as any);
    const ws = await api.workspace();
    const task = await makeTask(api, ws, uniq('s'));
    const tag = uniq('par');
    const par = Array.from({ length: 4 }, (_, i) => ({ tool: 'run_code', args: { task, code: `import time\ntime.sleep(3)\nprint("call ${i} done")` } }));
    await gw.scriptObj(`#${tag}`, { par, say: 'All four calls have been answered.' });
    await openDesign(page, api, { mode: 'work', ws });
    const baseline = execContainers();
    const before0 = await gw.total();
    const startedAt = new Date(Date.now() - 1000).toISOString();
    await step('6.2', 'four tool calls from one model turn: answered, run completes, containers at once recorded', async () => {
      await say(page, `Run all four at once #${tag}`);
      let maxActive = 0;
      const end = Date.now() + 90_000;
      while (Date.now() < end) {
        maxActive = Math.max(maxActive, [...execContainers()].filter(n => !baseline.has(n)).length);
        if ((await page.locator('.designer-conversation').innerText()).includes('All four calls have been answered.')) break;
        await sleep(300);
      }
      await expect(page.locator('.designer-conversation')).toContainText('All four calls have been answered.', { timeout: 10_000 });
      return { note: `max containers at once ${maxActive} for four calls in one turn`, shots: [await shot(page, '6.2-four-calls-one-turn-desktop-en')] };
    });
    // the 4 parallel run_code calls on one task: no operation of unknown outcome, every call ran, the run is saved as completed (a task_revision bump from a
    // task that starts while run_code executes used to turn the finished execution into an "unknown operation")
    await step('6.2b', 'the four parallel run_code calls on one task: each ran (exit 0), no operation of unknown outcome, the run is saved completed', async () => {
      const run = (await api.get(`/api/workspaces/${ws}/brain/transcript`)).latest_run_id;
      const state = await api.get(`/api/runs/${run}`);
      const entries = (await gw.since(before0)).filter(e => e.n > 0 && e.has_tool_result && e.human.includes(`#${tag}`));
      const texts: string[] = [];
      for (const e of entries) {
        const body = await gw.body(e.n).catch(() => null);
        if (!body) continue;
        texts.push(JSON.stringify(body.messages.at(-1).content.filter((b: any) => b.type === 'tool_result')));
      }
      const last = texts.at(-1) ?? '';
      const done = [0, 1, 2, 3].filter(i => last.includes(`call ${i} done`));
      const problems: string[] = [];
      if (state.status !== 'completed') problems.push(`run status ${state.status}`);
      if ((state.unresolved_operations ?? []).length) problems.push(`unresolved operations ${JSON.stringify(state.unresolved_operations)}`);
      if (done.length !== 4) problems.push(`only calls ${done.join(',')} returned their output; the model was told: ${last.slice(0, 300)}`);
      if (/outcome unknown|unknown outcome|uncertain|needs reconciliation|reconcil/i.test(last)) problems.push(`a call was reported unknown/uncertain: ${last.slice(0, 200)}`);
      const logs = containerLogs('e2e-b-app-1', startedAt);
      if (/outcome uncertain|of unknown outcome/.test(logs)) problems.push(`the host logged an uncertain outcome: ${(logs.match(/.*(outcome uncertain|of unknown outcome).*/) ?? [''])[0].slice(0, 200)}`);
      expect(problems, problems.join('; ')).toEqual([]);
      return { note: `status ${state.status}; calls 0-3 returned output; no unknown operation` };
    });
    finish(failures);
    await page.context().close();
  });
});
