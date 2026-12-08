// Lane B (rerun): probes of the earlier "low" defects and a sweep of the host's own log, run last.
//   L1  a file that was never written is a 404 (a typed-draft design saves no design/proposed-spec.json; the Design tab must not say "Saved proposal unavailable")
//   L2  the evaluation scan names an operation of unknown outcome once, not every pass
//   L3  the host's log over the whole run: no Traceback, and the ERROR lines are listed
import { expect, test } from '@playwright/test';
import { execFileSync } from 'node:child_process';
import fs from 'node:fs';
import path from 'node:path';
import { Api, HOME, LOGS, UI, appLogs, finish, openPage, record, shot, sleep, stepper, uniq } from './lib';

test('L1 a file that was never written is a 404, not a 400 refusal; the Design tab does not call it unavailable', async ({ browser }) => {
  const failures: string[] = [];
  const page = await openPage(browser, { vp: 'desktop', lang: 'en' });
  const step = stepper(() => page, failures);
  const api = new Api('owner');
  const ws = await api.workspace();
  await step('L1a', 'GET /api/workspaces/{ws}/files/design/proposed-spec.json of a fresh workspace is 404 "no such file"', async () => {
    const r = await fetch(`${(api as any).base}/api/workspaces/${ws}/files/design/proposed-spec.json`, { headers: { Authorization: `Bearer ${(await import('./lib')).token('owner')}` } });
    const text = await r.text();
    expect(r.status, `status ${r.status}: ${text}`).toBe(404);
    expect(JSON.parse(text)).toEqual({ detail: 'no such file' });
    const refused = await fetch(`${(api as any).base}/api/workspaces/${ws}/files/%2e%2e/%2e%2e/etc/passwd`, { headers: { Authorization: `Bearer ${(await import('./lib')).token('owner')}` } });
    expect([400, 404], `an unusable path got ${refused.status}`).toContain(refused.status);
    return { note: `missing file -> ${r.status} ${text}; ../../etc/passwd -> ${refused.status}` };
  });
  await step('L1b', 'the Design tab of a workspace with no saved proposal does not say "Saved proposal unavailable"', async () => {
    await page.goto(`${UI}/workspaces/${ws}/agent/design`);
    await expect(page.locator('#blueprint-purpose')).toBeVisible({ timeout: 45_000 });
    await sleep(2500);
    const body = await page.locator('body').innerText();
    expect(body).not.toMatch(/Saved proposal unavailable/);
    return { shots: [await shot(page, 'L1-design-no-saved-proposal-desktop-en')] };
  });
  finish(failures);
  await page.context().close();
});

// L2, L4, L6 are the Studio's own lows (lane B first run): the operator probe, the attachment row at the screen edge, the sample-data section.
test('L2/L4/L6 the Studio\'s lows: one operator probe, the attachment row inside the screen, no sample orders for an FAQ agent', async ({ browser }) => {
  const failures: string[] = [];
  const page = await openPage(browser, { vp: 'phone', lang: 'en' });
  const step = stepper(() => page, failures);
  const probes: string[] = [];
  page.on('request', r => { if (/\/api\/admin\//.test(r.url())) probes.push(new URL(r.url()).pathname); });
  const api = new Api('owner');
  const ws = await api.workspace();
  await step('L2a', 'a person who is not the operator triggers the operator probe once per sign-in, not on every page', async () => {
    for (const path of ['/', '/inbox', `/workspaces/${ws}/agent/design`, `/workspaces/${ws}/agent/try`, '/']) { await page.goto(`${UI}${path}`); await sleep(1200); }
    expect(probes.length, `operator probes: ${JSON.stringify(probes)}`).toBeLessThanOrEqual(1);
    return { note: `${probes.length} operator probe(s) over five page loads` };
  });
  await step('L4', 'phone width: the attachment row is inside the screen with the page margin, not touching the edge', async () => {
    await page.goto(`${UI}/workspaces/${ws}/agent/design`);
    const attach = page.getByRole('button', { name: 'Attach files' });
    await expect(attach).toBeVisible({ timeout: 30_000 });
    const box = await attach.boundingBox();
    expect(box!.x, `the Attach files button starts at x=${box!.x}`).toBeGreaterThanOrEqual(12);
    return { shots: [await shot(page, 'L4-attachment-row-phone-en')] };
  });
  await step('L6', 'an FAQ agent that asked for no connection is not offered the made-up shop (orders) sample data', async () => {
    const cache = path.join(LOGS, 'built-b2.json');
    const built = JSON.parse(fs.readFileSync(cache, 'utf8')) as { ws: string };
    const owner = await openPage(browser, { vp: 'desktop', lang: 'en', who: 'b2' });
    await owner.goto(`${UI}/workspaces/${built.ws}/agent/try`);
    await expect(owner.locator('.agent-try-pane')).toBeVisible({ timeout: 30_000 });
    await sleep(1500);
    const text = await owner.locator('main').innerText();
    const s = await shot(owner, 'L6-try-tab-faq-agent-desktop-en');
    await owner.context().close();
    expect(text, 'the sample-data section is for an agent that asked for a connection').not.toMatch(/Try on sample data|made-up shop/);
    return { shots: [s] };
  });
  finish(failures);
  await page.context().close();
});

test('L2/L3 the host\'s log over the whole run: unknown outcomes named once; no Traceback', async () => {
  const failures: string[] = [];
  const step = stepper(() => undefined, failures);
  const since = fs.existsSync(path.join(LOGS, 'run-all.started')) ? fs.readFileSync(path.join(LOGS, 'run-all.started'), 'utf8').trim() : undefined;
  const log = appLogs(since);
  fs.writeFileSync(path.join(LOGS, 'app-log-sweep.txt'), log);
  await step('L2', 'the scan names a run\'s operation of unknown outcome once per process, not on every pass', async () => {
    // once per process: the host restarts several times in this suite (7.6, 3.5), so only the log of the CURRENT process counts; it has scanned many times by now
    const startedAt = execFileSync('docker', ['inspect', '--format', '{{.State.StartedAt}}', 'e2e-b-app-1'], { encoding: 'utf8' }).trim();
    const current = appLogs(startedAt);
    const passes = (current.match(/task wake deferred/g) ?? []).length;
    const counts = new Map<string, number>();
    for (const m of current.matchAll(/scanner: run (run_[0-9a-f]{32}) has (\d+) operation\(s\) of unknown outcome/g)) counts.set(m[1], (counts.get(m[1]) ?? 0) + 1);
    const repeated = [...counts].filter(([, n]) => n > 1);
    expect(repeated, `runs named more than once: ${JSON.stringify(repeated)}`).toEqual([]);
    return { note: `${counts.size} run(s) named, each once in this process (${passes} task-wake lines show it scanned repeatedly); over the whole suite a run was named ${Math.max(0, ...[...log.matchAll(/scanner: run (run_[0-9a-f]{32}) has/g)].reduce((m, x) => m.set(x[1], (m.get(x[1]) ?? 0) + 1), new Map<string, number>()).values())} times, once per restart` };
  });
  await step('L3', 'no Traceback in the host\'s log since the suite started, except one cut off by a graceful-shutdown timeout (listed); ERROR lines listed', async () => {
    const parts = log.split('Traceback (most recent call last)');
    const shutdown: string[] = [], unexpected: string[] = [];
    for (let i = 1; i < parts.length; i++) {
      const before = parts[i - 1].slice(-300);
      const where = (parts[i].match(/agentogami\/hosts\/(\w+)\.py", line \d+, in (\w+)/g) ?? []).slice(-1)[0] ?? '?';
      (/timeout graceful shutdown exceeded/.test(before) ? shutdown : unexpected).push(where.slice(0, 120));
    }
    const errors = [...new Set((log.match(/^\S+ \S+ ERROR .*$/gm) ?? []).map(l => l.slice(0, 160)))];
    record('L3-errors', 'distinct ERROR lines in the host log, and Tracebacks cut off by a shutdown timeout', 'INFO', `${errors.length} ERROR line(s): ${errors.slice(0, 4).join(' // ')}; ${shutdown.length} Traceback(s) of a request cancelled at shutdown: ${shutdown.join(' // ')}`);
    expect(unexpected, `Tracebacks that are not a shutdown cancellation: ${unexpected.join(' // ')}; distinct ERROR lines: ${errors.slice(0, 3).join(' // ')}`).toEqual([]);
    return { note: `0 unexpected Tracebacks; ${shutdown.length} request(s) cancelled when the host was stopped; ${errors.length} distinct ERROR line(s)` };
  });
  finish(failures);
});
