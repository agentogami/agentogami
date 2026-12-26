// Lane B step 3: a BUILT agent in the Studio: Home, the blueprint, Try & runs (the run console on the built agent), the Versions tab
// (V1 live, a second version, rollback), Go live; and step 5: knowledge isolation between two workspaces.
// The design session is the ladder's, driven over HTTP (ladder.ts); every UI step here is a person's click.
import { expect, test } from '@playwright/test';
import fs from 'node:fs';
import path from 'node:path';
import { Api, LOGS, PROFILES, SOLO_PROFILE, T, UI, WORDS, compose, finish, gw, langOf, openContext, openPage, record, shot, sleep, stepper, uniq, waitHealthy, wordsOf } from './lib';
import { RUNG_FAQ, designAndBuild, ingestDocument, judgePin, lastToolResults, rungKnowledge, selfTestAndDeliver, tryRun, turn, type Built } from './ladder';

const RAW_ID = /\b(ws_[0-9a-f]{12}|run_[0-9a-f]{32}|task_[0-9a-f]{16,}|sha256:[0-9a-f]{16,})\b/;
let built: Built;
let api: Api;
const by = (page: import('@playwright/test').Page, en: RegExp, fa: RegExp) => (langOf(page) === 'fa' ? fa : en);

async function waitSelfTest(api: Api, ws: string, timeoutMs = 120_000) {
  const end = Date.now() + timeoutMs;
  for (;;) {
    const card = await api.get(`/api/workspaces/${ws}/designer/review`);
    if (card.current_phase === 'deliver' || card.deliver?.available) return card;
    if (Date.now() > end) throw new Error(`the self-test did not finish: ${JSON.stringify(card.phases).slice(0, 400)}`);
    await sleep(2000);
  }
}

test.describe('3 a built agent', () => {
  // The agent is built once and remembered in $E2E_B_HOME/logs/built-b2.json: a failing test restarts Playwright's worker, and the
  // next test must not build it again. Delete the file (or `stack.sh down -v`) to build a fresh one.
  test.beforeAll(async () => {
    test.setTimeout(400_000);
    api = new Api('b2');
    const cache = path.join(LOGS, SOLO_PROFILE ? `built-b2-${SOLO_PROFILE}.json` : 'built-b2.json');
    try {
      const saved = JSON.parse(fs.readFileSync(cache, 'utf8')) as { ws: string; rung: string };
      await api.get(`/api/workspaces/${saved.ws}/status`);
      built = { api, ws: saved.ws, rung: RUNG_FAQ, buildHash: '', log: ['reused'] };
      return;
    } catch { /* build a new one */ }
    built = await designAndBuild(api, RUNG_FAQ, { name: 'Blue Door FAQ' });
    await selfTestAndDeliver(built, judgePin());
    await waitSelfTest(api, built.ws);
    fs.writeFileSync(cache, JSON.stringify({ ws: built.ws, rung: 'faq' }));
  });

  for (const { vp, lang } of PROFILES) {
    const p = `${vp}-${lang}`;
    const fa = lang === 'fa';
    const W = WORDS[lang];
    test(`3.1 Home, blueprint and Try & runs ${p}`, async ({ browser }) => {
      const failures: string[] = [];
      const page = await openPage(browser, { vp, lang, who: 'b2' });
      const step = stepper(() => page, failures);
      await step(`3.1a-${p}`, `Home lists the built agent by its name with a real status and no raw IDs (${p})`, async () => {
        await page.goto(`${UI}/`);
        await expect(page.getByText('Blue Door FAQ').first()).toBeVisible({ timeout: 30_000 });
        const body = await page.locator('main').innerText();
        expect(body).not.toMatch(RAW_ID);
        return { note: body.split('Blue Door FAQ')[1]?.replace(/\n+/g, ' | ').slice(0, 140), shots: [await shot(page, `3.1-home-with-agent-${p}`)] };
      });
      await step(`3.1b-${p}`, `the Design tab's blueprint after a passing self-test: Test is verified, the tracker moves to Review/Go live (${p})`, async () => {
        // Studio redesign slice 3: the blueprint and the review card are Advanced-view information
        await page.addInitScript(() => {
          const read = Storage.prototype.getItem;
          Storage.prototype.getItem = function (key: string) { const stored = read.call(this, key); return stored === null && key.startsWith('agentogami:view:') ? 'advanced' : stored; };
        });
        await page.goto(`${UI}/workspaces/${built.ws}/agent/design`);
        // at phone width the Design tab has two panes, Chat and Agent (05.26): the blueprint is on the Agent pane
        if (vp === 'phone') await page.getByRole('tab', { name: W.agentPane, exact: true }).click();
        await expect(page.locator('#blueprint-purpose')).toBeVisible({ timeout: 45_000 });
        await expect(page.getByText(W.reviewTitle, { exact: true })).toBeVisible({ timeout: 45_000 });
        await sleep(2500);       // the review card fills in after the blueprint
        const text = await page.locator('.agent-page-content').innerText();
        expect(text).not.toMatch(RAW_ID);
        expect(text, 'the old "BUILD DIRTY" style terms are gone').not.toMatch(/BUILD DIRTY|LEDGER UNAVAILABLE|dev spec|§/);
        return { shots: [await shot(page, `3.1-design-blueprint-${p}`), ...(vp === 'phone' ? [] : [await shot(page, `3.1-design-blueprint-full-${p}`, { full: true })])] };
      });
      await step(`3.1c-${p}`, `Try & runs: starter questions, a question to the built agent is answered in the run console and saved (${p})`, async () => {
        await page.goto(`${UI}/workspaces/${built.ws}/agent/try`);
        const box = page.locator('.agent-try-pane').getByLabel(W.messageAgent);
        await expect(box).toBeVisible({ timeout: 30_000 });
        const before = await shot(page, `3.1-try-empty-${p}`);
        await box.fill('What time do you open?');
        await page.locator('.agent-try-pane').getByRole('button', { name: W.send, exact: true }).click();
        await expect(page.locator('main')).toContainText('We open at 8am.', { timeout: 40_000 });
        const body = await page.locator('main').innerText();
        expect(body).not.toMatch(RAW_ID);
        return { shots: [before, await shot(page, `3.1-try-answered-${p}`)] };
      });
      finish(failures);
      await page.context().close();
    });
  }

  test('3.2 Try & runs: stop mid-answer, a second question, Flag, and the feedback switch', async ({ browser }) => {
    const failures: string[] = [];
    const page = await openPage(browser, { vp: 'desktop', lang: 'en', who: 'b2' });
    const step = stepper(() => page, failures);
    await step('3.2a', 'a long answer from the built agent can be stopped; the console then accepts another question', async () => {
      await page.goto(`${UI}/workspaces/${built.ws}/agent/try`);
      const hold = `th-${uniq()}`;
      const box = page.locator('.agent-try-pane').getByLabel(wordsOf(page).messageAgent);
      await box.fill(`Do you deliver? [[hold ${hold}]]`);
      await page.locator('.agent-try-pane').getByRole('button', { name: wordsOf(page).send, exact: true }).click();
      const stop = page.locator('.agent-try-pane').getByRole('button', { name: wordsOf(page).stop, exact: true });
      await expect(stop).toBeVisible({ timeout: 30_000 });
      const during = await shot(page, '3.2-try-running-desktop-en');
      await stop.click();
      await gw.release(hold);
      await expect(page.locator('main')).toContainText(wordsOf(page).stoppingOrStopped, { timeout: 40_000 });
      const stopped = await shot(page, '3.2-try-stopped-desktop-en');
      await box.fill('Can I return a cake?');
      await page.locator('.agent-try-pane').getByRole('button', { name: wordsOf(page).send, exact: true }).click();
      await expect(page.locator('main')).toContainText('Cakes cannot be returned', { timeout: 40_000 });
      return { shots: [during, stopped, await shot(page, '3.2-try-second-question-desktop-en')] };
    });
    await step('3.2b', 'the Flag button on the answer just given marks it for review; the Inbox then says a comment is waiting for review', async () => {
      // the Flag sits beside the finished answer of the open console (a reload starts a clean console), so this continues step 3.2a's page
      const flag = page.getByRole('button', { name: T(page, 'Flag this answer') }).first();
      await expect(flag).toBeVisible({ timeout: 30_000 });
      await flag.click();
      await page.getByLabel(by(page, /What was wrong/, /چه مشکلی داشت/)).fill('This answer should mention the weekend hours.');
      await page.getByRole('button', { name: T(page, 'Flag'), exact: true }).click();
      await expect(page.getByText(by(page, /^Flagged\./, /^پرچم‌گذاری شد/))).toBeVisible({ timeout: 20_000 });
      const flagged = await shot(page, '3.2-flagged-desktop-en');
      await page.goto(`${UI}/inbox`);
      await expect(page.getByText(by(page, /comment.* waiting for your review|Comments to review/i, /نظر منتظر بازبینی شماست|نظرهای در انتظار بازبینی/)).first()).toBeVisible({ timeout: 30_000 });
      return { shots: [flagged, await shot(page, '3.2-inbox-comments-to-review-desktop-en')] };
    });
    await step('3.2d', 'the Quality tab in Simple view shows no raw hash or ID, and says in plain words that the self-test passed', async () => {
      await page.goto(`${UI}/workspaces/${built.ws}/agent/quality`);
      await expect(page.getByText(by(page, /passed/, /قبول شد/)).first()).toBeVisible({ timeout: 30_000 });
      const text = await page.locator('.agent-page-content').innerText();
      const hex = text.match(/\b[0-9a-f]{40,}\b/g) ?? [];
      const shots = [await shot(page, '3.2-quality-tab-desktop-en')];
      expect(hex, `the Quality tab shows a raw hash in plain view: ${hex[0]?.slice(0, 24)}…`).toEqual([]);
      expect(text).not.toMatch(RAW_ID);
      return { shots };
    });
    await step('3.2c', 'the per-agent feedback switch is a clear on/off with its notice', async () => {
      await page.goto(`${UI}/workspaces/${built.ws}/agent/try`);
      const region = page.getByText(T(page, 'Customer feedback')).first();
      await expect(region).toBeVisible({ timeout: 30_000 });
      const toggle = page.getByRole('checkbox', { name: by(page, /rate|feedback/i, /امتیاز|بازخورد/) }).or(page.getByRole('switch')).first();
      const state = await toggle.isChecked().catch(() => null);
      return { note: `feedback switch is ${state === null ? 'not a checkbox' : state ? 'on' : 'off'} by default`, shots: [await shot(page, '3.2-feedback-switch-desktop-en')] };
    });
    finish(failures);
    await page.context().close();
  });

  test('3.4 Go live: the one click after a passing self-test; the page says so', async ({ browser }) => {
    const failures: string[] = [];
    const page = await openPage(browser, { vp: 'desktop', lang: 'en', who: 'b2' });
    const step = stepper(() => page, failures);
    await step('3.4', 'the Go live card in the conversation offers Go live; one click delivers and the card says the agent is going live', async () => {
      await page.goto(`${UI}/workspaces/${built.ws}/agent/design`);
      // Studio redesign slice 3: Go live is a card in the conversation, in both views and at every width
      const goCard = page.getByRole('region', { name: 'Go live', exact: true });
      const go = goCard.getByRole('button', { name: T(page, 'Go live'), exact: true });
      await expect(go, 'a Go live button once the self-test has passed').toBeVisible({ timeout: 60_000 });
      const before = await shot(page, '3.4-go-live-offered-desktop-en');
      await go.click();
      await expect(goCard.getByRole('heading', { name: /going live|is live/i }).or(goCard.getByText(/is live/))).toBeVisible({ timeout: 60_000 });
      const card = await api.get(`/api/workspaces/${built.ws}/designer/review`);
      expect(card.deliver.clicked, 'the delivery click is recorded').toBe(true);
      return { shots: [before, await shot(page, '3.4-live-desktop-en')] };
    });
    await step('3.4b', 'the exported project carries the agent\'s own name, not the internal workspace id (it becomes the delivered agent\'s docs title, /v1/models id and widget title)', async () => {
      const r = await fetch(`${(api as any).base}/api/workspaces/${built.ws}/export`, { method: 'POST', headers: { Authorization: `Bearer ${(await import('./lib')).token('b2')}`, 'Content-Type': 'application/json' }, body: JSON.stringify({ client: 'blue-door-faq', audience: 'customer' }) });
      expect(r.status, `export -> ${r.status}`).toBe(200);
      const file = path.join(LOGS, 'export-3.4b.zip');
      fs.writeFileSync(file, Buffer.from(await r.arrayBuffer()));
      const { execFileSync } = await import('node:child_process');
      const name = JSON.parse(execFileSync('unzip', ['-p', file, 'agent.yaml'], { encoding: 'utf8' })).name as string;
      expect(name, `the exported agent is named ${JSON.stringify(name)}; the person named it "Blue Door FAQ"`).not.toMatch(/^ws_[0-9a-f]{12}$/);
      return { note: `exported agent name ${JSON.stringify(name)}` };
    });
    finish(failures);
    await page.context().close();
  });

  test('3.3 Versions: V1 live, a second version built on a change, rollback in two steps', async ({ browser }) => {
    const failures: string[] = [];
    const page = await openPage(browser, { vp: 'desktop', lang: 'en', who: 'b2' });
    const step = stepper(() => page, failures);
    await step('3.3a', 'the Versions tab shows V1 as the live design with its one-version history', async () => {
      await page.goto(`${UI}/workspaces/${built.ws}/agent/versions`);
      await expect(page.getByText(by(page, /V1\s*·\s*LIVE/i, /نسخهٔ\s*[1۱]\s*·\s*فعال/)).first()).toBeVisible({ timeout: 30_000 });
      const text = await page.locator('.agent-page-content').innerText();
      expect(text).not.toMatch(RAW_ID);
      return { note: text.replace(/\n+/g, ' | ').slice(0, 200), shots: [await shot(page, '3.3-versions-v1-desktop-en')] };
    });
    await step('3.3b', 'a changed design is built as V2 (the client approves the one card) and the Versions tab then lists both with the diff', async () => {
      // P97a: the agent is built, so the change is a patch of the instructions it has (edit_purpose, which needs no hash) and, as
      // every change to a built agent (05.60), carries its why; a whole set_purpose would be refused (it must name the hash it replaces)
      const ops = [{ op: 'edit_purpose', old: RUNG_FAQ.instructions, new: RUNG_FAQ.instructions + ' When asked about weekends, say we are open every day.',
        evidence: { kind: 'client_words', text: RUNG_FAQ.needs.split('. ')[0] }, why: 'The client asked it to mention that we are open at the weekend.' }];
      const design = await turn(api, built.ws, 'Please also mention that we are open at the weekend. ' + RUNG_FAQ.needs.split('. ')[0] + '.', {
        steps: [{ tool: 'propose_agent_ops', args: { ops } }], say: 'I changed the purpose.' });
      const hash: string = (design.results.at(-1) as any)?.build_hash;
      expect(hash, 'a build hash for the changed draft').toBeTruthy();
      const shown = await api.get(`/api/workspaces/${built.ws}/purpose`);
      if (shown.subject_ref) await api.post(`/api/workspaces/${built.ws}/purpose`, { subject_ref: shown.subject_ref, request_id: uniq('p2') }).catch(() => undefined);
      const build = await turn(api, built.ws, 'Please build the change.', { steps: [{ tool: 'brain.build_agent', args: { workspace_id: built.ws, spec_hash: hash } }], say: 'V2 is built.' }, { approve: true });
      expect(build.result.status).toBe('completed');
      await page.goto(`${UI}/workspaces/${built.ws}/agent/versions`);
      await expect(page.getByText(by(page, /V2\s*·\s*LIVE/i, /نسخهٔ\s*[2۲]\s*·\s*فعال/)).first()).toBeVisible({ timeout: 30_000 });
      const text = await page.locator('.agent-page-content').innerText();
      // L5: a changed instruction is not shown beside "no changes"
      expect(text, 'the V1 to V2 card counts its change').not.toMatch(by(page, /no changes/i, /بدون تغییر/));
      return { note: text.replace(/\n+/g, ' | ').slice(0, 300), shots: [await shot(page, '3.3-versions-v2-desktop-en')] };
    });
    await step('3.3c', 'rollback is offered for V1, asks first (arm, then confirm) and says what it does not restore', async () => {
      const arm = page.getByRole('button', { name: by(page, /Roll ?back|Return to V?1|Restore/i, /بازگشت به نسخهٔ\s*[1۱]/) }).first();
      await expect(arm, 'a rollback control for V1').toBeVisible({ timeout: 30_000 });
      await arm.click();
      const armed = await shot(page, '3.3-rollback-armed-desktop-en');
      const text = await page.locator('.agent-page-content').innerText();
      expect(text, 'the confirm step names what is not restored').toMatch(by(page, /not restored|stay|earlier copies|knowledge base|memory/i, /برنمی‌گردد|می‌مانند|پایگاه دانش|حافظه/));
      const confirm = page.getByRole('button', { name: by(page, /Confirm|Yes, (roll ?back|restore|return)|Restore V1/i, /^تأیید/) }).first();
      await confirm.click();
      // the rollback must actually happen: the page says version 1 is the current design again (a refusal shows a red line instead; "restored" also appears in the confirm text, so it proves nothing)
      const refusal = page.getByText(/cannot be restored|has missing or invalid restoration|unfinished work/);
      const done = page.getByText(by(page, /Version 1 is the current design again/i, /نسخهٔ\s*[1۱]\s*دوباره طراحی کنونی است/));
      await expect(done.or(refusal).first()).toBeVisible({ timeout: 60_000 });
      const shotAfter = await shot(page, '3.3-rollback-done-desktop-en');
      expect(await refusal.count() ? await refusal.first().innerText() : '', 'the host refused the rollback').toBe('');
      await expect(done.first()).toBeVisible();
      return { shots: [armed, shotAfter] };
    });
    finish(failures);
    await page.context().close();
  });
});

test.describe('3 self-test robustness', () => {
  test('3.5 a restart between the build and the self-test: the self-test still starts and passes', async () => {
    test.setTimeout(420_000);
    const failures: string[] = [];
    const step = stepper(() => undefined, failures);
    const who = new Api('b5');
    await step('3.5', 'build an agent, restart the host, then run the self-test: the report arrives (a fresh process has assembled nothing yet)', async () => {
      const b = await designAndBuild(who, RUNG_FAQ, { name: 'Restart check' });
      compose('restart', 'app');
      await waitHealthy();
      await selfTestAndDeliver(b, judgePin());
      const card = await waitSelfTest(who, b.ws, 150_000).catch(e => { throw new Error(`after a restart the self-test never finished: ${(e as Error).message}`); });
      return { note: `phase ${card.current_phase}` };
    });
    finish(failures);
  });

  test('3.6 a person can self-test more than two agents (the shipped brain allows 2 active tasks per person)', async () => {
    test.setTimeout(900_000);
    const failures: string[] = [];
    const step = stepper(() => undefined, failures);
    const who = new Api('b6');
    const done: string[] = [];
    for (const n of [1, 2, 3]) {
      await step(`3.6-${n}`, `agent number ${n} of one person: build, self-test, report`, async () => {
        const b = await designAndBuild(who, RUNG_FAQ, { name: `Self-test capacity ${n}` });
        await selfTestAndDeliver(b, judgePin());
        const card = await waitSelfTest(who, b.ws, 100_000).catch(e => { throw new Error(`agent ${n}: ${(e as Error).message}`); });
        done.push(b.ws);
        return { note: `agent ${n}: phase ${card.current_phase}` };
      });
    }
    finish(failures);
  });
});

// ---- step 5: knowledge isolation between workspaces -----------------------------------------------------------------
const MENU_A = '# Menu\n\nBlue Door Cafe, Main Street shop.\n\nA croissant costs 4 euros. The special of the Main Street shop is rosewater lemonade.\n';
const MENU_B = '# Menu\n\nBlue Door Cafe, Airport kiosk.\n\nA croissant costs 9 euros. The special of the Airport kiosk is cardamom coffee.\n';
const MENU_C = '# Menu\n\nSea View Bistro, another company.\n\nA croissant costs 6 euros. The special of the Sea View Bistro is saffron tea.\n';

test.describe('5 knowledge isolation', () => {
  test('5.1 two workspaces with a same-named document keep their own passages; another company sees neither', async ({ browser }) => {
    const failures: string[] = [];
    const a = new Api('b3'), b = new Api('b4'), c = new Api('outsider');
    const [wsA, wsB, wsC] = [await a.workspace(), await b.workspace(), await c.workspace()];
    for (const [api, ws, name] of [[a, wsA, 'Main Street'], [b, wsB, 'Airport'], [c, wsC, 'Sea View']] as const) { await api.put(`/api/workspaces/${ws}/name`, { name: `Cafe ${name}` }); await api.mode(ws, 'work'); }
    const page = await openPage(browser, { vp: 'desktop', lang: 'en', who: 'b3' });
    const step = stepper(() => page, failures);
    await step('5.0', 'the same file name, three different contents, are read into three workspaces (two of one company, one of another)', async () => {
      const got = [await ingestDocument(a, wsA, { name: 'menu.md', text: MENU_A }), await ingestDocument(b, wsB, { name: 'menu.md', text: MENU_B }), await ingestDocument(c, wsC, { name: 'menu.md', text: MENU_C })];
      return `read: ${got.map(g => g.state).join(', ')}`;
    });
    const search = async (api: Api, ws: string, label: string) => {
      const tag = uniq('q');
      const t = await turn(api, ws, `What does a croissant cost? ${label}`, { steps: [{ tool: 'search_knowledge', args: { query: 'croissant price special menu', top_k: 5 } }], say: 'Searched.' }, { mode: 'chat' });
      return { run: t.run, text: JSON.stringify(t.results) };
    };
    const found: Record<string, string> = {};
    await step('5.1a', 'searching from workspace A finds A\'s passage and never B\'s or the other company\'s', async () => {
      const r = await search(a, wsA, 'in A');
      found.A = r.text;
      expect(r.text, 'A finds its own passage').toContain('4 euros');
      for (const bad of ['9 euros', 'Airport', 'cardamom', '6 euros', 'Sea View', 'saffron']) expect(r.text, `A's search shows another workspace's passage (${bad})`).not.toContain(bad);
    });
    await step('5.1b', 'searching from workspace B finds B\'s passage and never A\'s', async () => {
      const r = await search(b, wsB, 'in B');
      found.B = r.text;
      expect(r.text).toContain('9 euros');
      for (const bad of ['4 euros', 'Main Street', 'rosewater', '6 euros', 'Sea View']) expect(r.text, `B's search shows another workspace's passage (${bad})`).not.toContain(bad);
    });
    await step('5.1c', 'another company\'s search finds only its own passage', async () => {
      const r = await search(c, wsC, 'in C');
      expect(r.text).toContain('6 euros');
      for (const bad of ['4 euros', '9 euros', 'Main Street', 'Airport']) expect(r.text).not.toContain(bad);
    });
    await step('5.1d', 'fetching a passage by id from the other workspace is refused (the id of B\'s passage, asked in A)', async () => {
      const ids = [...found.B.matchAll(/(?:passage_id|chunk_id|id)\\?"?:\s*\\?"([0-9a-f]{16,64})/g)].map(m => m[1]);
      if (!ids.length) return 'B\'s passage ids are not in the search result text; fetch not attempted';
      const t = await turn(a, wsA, `Please fetch that passage ${uniq('f')}`, { steps: [{ tool: 'fetch_passage', args: { passage_id: ids[0] } }], say: 'Fetched.' }, { mode: 'chat' });
      const text = JSON.stringify(t.results);
      expect(text, 'B\'s passage text must not come back to A').not.toContain('9 euros');
      return { note: `fetch of B's passage from A: ${text.slice(0, 160)}` };
    });
    await step('5.1e', 'the UI shows the same: A\'s designer chat displays only A\'s passage', async () => {
      await page.goto(`${UI}/workspaces/${wsA}/agent/design`);
      await expect(page.locator('.designer-conversation')).toContainText('Searched.', { timeout: 30_000 });
      const text = await page.locator('.designer-conversation').innerText();
      expect(text).not.toContain('9 euros');
      return { shots: [await shot(page, '5.1-workspace-A-search-desktop-en')] };
    });
    finish(failures);
    await page.context().close();
  });
});

const GUIDE_A = '# Allergen guide\n\nMain Street shop. Our brownies contain nuts. Our scones contain gluten and milk.\n';
const GUIDE_B = '# Allergen guide\n\nAirport kiosk. Our brownies are nut free. Our scones contain pecans and almonds.\n';

test.describe('5 knowledge isolation between BUILT agents', () => {
  test('5.2 two built customer agents, one file name, two guides: each answers from its own workspace only', async ({ browser }) => {
    test.setTimeout(420_000);
    const failures: string[] = [];
    const a = new Api('b7'), b = new Api('b8');
    const step = stepper(() => undefined, failures);
    let builtA: Built, builtB: Built;
    await step('5.2a', 'both agents are designed and built with their own allergens.md (the client\'s approval of the one card each)', async () => {
      builtA = await designAndBuild(a, rungKnowledge(GUIDE_A), { name: 'Main Street allergens' });
      builtB = await designAndBuild(b, rungKnowledge(GUIDE_B), { name: 'Airport allergens' });
      return { note: `${builtA.log.join('; ')} | ${builtB.log.join('; ')}` };
    });
    const ask = async (who: Api, ws: string) => {
      const before = await gw.total();
      const result = await tryRun(who, ws, 'Which of your pastries contain nuts?');
      const entries = (await gw.since(before)).filter(e => e.n > 0 && e.has_tool_result);
      const texts: string[] = [];
      for (const e of entries) { const body = await gw.body(e.n).catch(() => null); if (body) texts.push(JSON.stringify(body.messages.at(-1).content.filter((x: any) => x.type === 'tool_result'))); }
      return { result, tool: texts.join(' ') };
    };
    await step('5.2b', 'agent A searched its own guide: A\'s passage came back, never B\'s', async () => {
      const r = await ask(a, builtA!.ws);
      expect(r.tool, `agent A's search returned: ${r.tool.slice(0, 300)}`).toContain('brownies contain nuts');
      for (const bad of ['nut free', 'pecans', 'Airport']) expect(r.tool, `agent A was shown B's passage (${bad})`).not.toContain(bad);
      return { note: `answer: ${JSON.stringify(r.result.output ?? r.result.partial)}` };
    });
    await step('5.2c', 'agent B searched its own guide: B\'s passage came back, never A\'s', async () => {
      const r = await ask(b, builtB!.ws);
      expect(r.tool, `agent B's search returned: ${r.tool.slice(0, 300)}`).toContain('nut free');
      for (const bad of ['brownies contain nuts', 'rosewater', 'Main Street']) expect(r.tool, `agent B was shown A's passage (${bad})`).not.toContain(bad);
    });
    await step('5.2d', 'another person cannot run or read agent A (a different principal gets 404)', async () => {
      const r = await fetch(`${(b as any).base}/api/workspaces/${builtA!.ws}/agent/runs`, { method: 'POST', headers: { Authorization: `Bearer ${(await import('./lib')).token('b8')}`, 'Content-Type': 'application/json' }, body: JSON.stringify({ input: 'hello', request_key: uniq('x') }) });
      expect([403, 404], `B starting a run on A's agent -> ${r.status}`).toContain(r.status);
    });
    await step('5.2e', 'in the UI, Try & runs of A shows A\'s answer and cites its own source', async () => {
      const page = await openPage(browser, { vp: 'desktop', lang: 'en', who: 'b7' as any });
      await page.goto(`${UI}/workspaces/${builtA!.ws}/agent/try`);
      await page.locator('.agent-try-pane').getByLabel('Message your agent').fill('Which of your pastries contain nuts?');
      await page.locator('.agent-try-pane').getByRole('button', { name: 'Send', exact: true }).click();
      await expect(page.locator('.agent-try-pane')).toContainText(/Done|Saved/, { timeout: 60_000 });
      const text = await page.locator('main').innerText();
      expect(text).not.toContain('nut free');
      const s = await shot(page, '5.2-try-agent-A-desktop-en');
      await page.context().close();
      return { shots: [s] };
    });
    finish(failures);
  });
});
