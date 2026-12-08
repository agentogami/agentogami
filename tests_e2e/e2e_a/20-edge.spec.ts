/** Lane A: EDGE CASES of the designer journey (each test makes its own workspace through the API, then drives the UI).
 *
 * Reload mid-stream, SSE reconnect, two tabs, deny, request changes, a stale card (409), the network dropping while the refresh route is
 * called, very long names, Persian names, no knowledge, many sources (100), keyboard-only, no raw ids (05.24), phone layout, Persian layout.
 * Needs the stack from `stack.sh up base` (the refresh route is in the tree). Screenshots: `e<NN>-<what>__<project>.png`. */
import { test, expect, msg, ui, pane, rawIds, visibleText, cafeDocument, shotTall, sendChat, pendingCard, only, CAFE, BUILD, CAFE_FA, BUILD_FA, type Page } from './lib';

// Every test leaves build cards waiting. They are decided (denied) after each test, so the next test runs on a host with nothing pending:
// the host's idle cost and the Inbox/approvals/blueprint reads grow with the number of waiting approvals (a finding in the report; R2 of
// 40-rerun-probes.spec.ts measures it on purpose), and a pile left by the earlier tests would otherwise slow every later one.
test.afterEach(async ({ api }) => {
  try { for (const a of (await api.approvals()).filter(x => x.status === 'pending')) await api.decide(a, 'deny'); } catch { /* best effort */ }
});

const approvalCard = (page: Page) => page.getByRole('region', { name: /^(Approval request|درخواست تأیید)$/ });
const design = (ws: string, run?: string) => `/workspaces/${ws}/agent/design${run ? `?brain_run=${run}` : ''}`;
const noOverflow = (page: Page) => page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth + 1);

test.describe('streaming and reconnect', () => {
  test('E01 reload in the middle of the designer reply', async ({ page, api, gw, signedIn, shot }, info) => {
    only(info, 'desktop-en', 'phone-en');
    await signedIn(page);
    const ws = await api.createWorkspace();
    await gw.set({ stream_delay_s: 0.5, first_token_delay_s: 0.3 });
    const run = await api.send(ws, CAFE);
    await page.goto(design(ws, run));
    await expect.poll(async () => (await page.getByRole('region', { name: 'Designer response' }).last().innerText()).length, { timeout: 30_000 }).toBeGreaterThan(70);
    await shot('e01-before-reload-midstream');
    await page.reload();
    await expect(page.getByRole('region', { name: 'Designer response' }).last()).toBeVisible({ timeout: 20_000 });
    await shot('e01-after-reload-still-working');
    await expect.soft(page.getByRole('button', { name: 'Stop', exact: true }), 'the run is still shown as running after the reload').toBeVisible();
    await expect(page.getByRole('button', { name: 'Stop', exact: true })).toHaveCount(0, { timeout: 60_000 });
    await page.waitForTimeout(1000);
    expect.soft(await page.getByText('I have drafted your agent').count(), 'the reply appears exactly once after reload + finish').toBe(1);
    expect.soft(await page.getByText('Hi — I design agents').count(), 'the empty-chat greeting is gone once the conversation has messages').toBe(0);
    await shot('e01-after-reload-finished');
  });

  test('E02 the live connection drops and comes back (SSE reconnect)', async ({ page, api, gw, signedIn, shot }, info) => {
    only(info, 'desktop-en', 'phone-en');
    await signedIn(page);
    const ws = await api.createWorkspace();
    await gw.set({ stream_delay_s: 0.4, hold_after: 8 });
    const run = await api.send(ws, CAFE);
    await page.goto(design(ws, run));
    await expect.poll(async () => (await page.getByRole('region', { name: 'Designer response' }).last().innerText()).length, { timeout: 30_000 }).toBeGreaterThan(60);
    ui('stop');                                                                  // the way to the app is cut (this stack's nginx)
    try {
      await expect(page.getByText('Connection lost')).toBeVisible({ timeout: 60_000 });
      await shot('e02-connection-lost');
      await expect.soft(page.getByRole('button', { name: 'Retry connection' })).toBeVisible();
    } finally { ui('start'); }
    await gw.release();
    await expect(page.getByRole('button', { name: 'Retry connection' })).toBeVisible({ timeout: 30_000 });
    await page.waitForTimeout(3000);                                              // nginx is back; does the page recover by itself?
    const recoveredAlone = !(await page.getByText('Connection lost').isVisible().catch(() => false));
    await shot('e02-nginx-back-before-retry');
    if (!recoveredAlone) await page.getByRole('button', { name: 'Retry connection' }).click();
    await expect(page.getByRole('button', { name: 'Stop', exact: true })).toHaveCount(0, { timeout: 60_000 });
    await expect.soft(page.getByText('Connection lost'), 'the error goes away once the run finished').toHaveCount(0);
    await page.waitForTimeout(800);
    expect.soft(await page.getByText('I have drafted your agent').count(), 'the reply appears once after the reconnect').toBe(1);
    test.info().annotations.push({ type: 'recovered by itself', description: String(recoveredAlone) });
    await shot('e02-after-reconnect-finished');
  });

  test('E03 busy and Stop: a message sent while busy is queued; Stop ends the run', async ({ page, api, gw, signedIn, shot }, info) => {
    only(info, 'desktop-en');
    await signedIn(page);
    const ws = await api.createWorkspace();
    await gw.set({ stream_delay_s: 0.5, hold_after: 8 });
    const run = await api.send(ws, CAFE);
    await page.goto(design(ws, run));
    await expect(page.getByRole('button', { name: 'Stop', exact: true })).toBeVisible({ timeout: 20_000 });
    await expect.poll(async () => (await page.getByRole('region', { name: 'Designer response' }).last().innerText()).length, { timeout: 30_000 }).toBeGreaterThan(40);
    await page.getByLabel('Message your designer').fill('Also, we close on Fridays.');
    await page.getByLabel('Message your designer').press('Enter');
    await expect.soft(page.getByRole('list', { name: 'Queued messages' }), 'a message sent while busy is queued, not lost').toBeVisible();
    await shot('e03-busy-with-queued-message');
    await page.getByRole('button', { name: 'Stop', exact: true }).click();
    await expect.soft(page.getByRole('button', { name: 'Stopping' }), 'Stop shows "Stopping" while the stop is pending').toBeVisible({ timeout: 10_000 });
    await shot('e03-stopping');
    await gw.release();
    const final = await api.wait(run, ['cancelled', 'completed', 'failed', 'limit_reached'], 60_000);
    expect.soft(final.status, 'the run ended as cancelled').toBe('cancelled');
    await expect(page.getByRole('button', { name: /^Stop(ping)?$/ })).toHaveCount(0, { timeout: 30_000 });
    await shot('e03-after-stop');
    await expect.soft(page.getByRole('region', { name: 'Designer response' }).last()).not.toContainText(/Stopping/, { timeout: 20_000 });
  });

  test('E04 a model failure shows a plain error with a way to retry', async ({ page, api, gw, signedIn, shot }, info) => {
    only(info, 'desktop-en');
    await signedIn(page);
    const ws = await api.createWorkspace();
    await gw.set({ reply_error: 9 });
    const run = await api.send(ws, CAFE);
    const final = await api.wait(run, ['completed', 'failed', 'cancelled', 'limit_reached', 'needs_reconciliation'], 120_000);
    await page.goto(design(ws, run));
    await expect(page.getByRole('region', { name: 'Designer response' }).last()).toBeVisible({ timeout: 30_000 });
    await page.waitForTimeout(1500);
    await shot('e04-model-failure');
    const text = await visibleText(page);
    expect.soft(final.status, 'the run did not pretend to succeed').not.toBe('completed');
    expect.soft(text, 'the failure is said in plain words').toMatch(/could not|did not|failed|try again|unavailable|stopped/i);
    expect.soft(rawIds(text).join('; '), 'no raw ids in the failure view').toBe('');
    await expect.soft(page.getByRole('region', { name: 'Designer response' }).last().getByRole('button', { name: /retry|try again|again|resend/i }),
      'a failed turn offers a way to try again right there').toBeVisible({ timeout: 3000 });
    expect.soft(text, 'a failed turn is not also labelled "Saved"').not.toMatch(/Failed\s*\n?\s*Saved/);
    // the person can go on: a new message works once the model is back
    await gw.reset();
    await sendChat(page, 'Please design it again: ' + CAFE);
    await expect(page.getByText('I have drafted your agent').first()).toBeVisible({ timeout: 60_000 });
    await shot('e04-after-model-back');
  });
});

test.describe('the build card under stress', () => {
  test('E05 deny on the card: nothing is built, the designer is told, no self-test starts', async ({ page, api, signedIn, shot, text, lang }, info) => {
    await signedIn(page);
    const t = (key: string, vars?: Record<string, string | number>) => msg(lang, key, vars);
    const { ws, approval } = await pendingCard(api, text.cafe, text.build);
    await page.goto(design(ws));
    const card = approvalCard(page);
    await expect(card).toBeVisible({ timeout: 30_000 });
    await card.getByRole('button', { name: t('approval.deny') }).click();
    await expect.soft(page.getByText(t('approval.decision.deny', { label: t('approval.build.label') }))).toBeVisible({ timeout: 15_000 });
    await shot('e05-denied');
    await expect.poll(async () => (await api.approvals()).find(a => a.approval_id === approval.approval_id)?.status ?? 'gone', { timeout: 15_000 }).not.toBe('pending');
    await expect(page.getByRole('button', { name: t('run.stop'), exact: true })).toHaveCount(0, { timeout: 60_000 });
    await expect.soft(page.getByText(lang === 'fa' ? /ساخته نشد/ : /I did not build it/)).toBeVisible({ timeout: 20_000 });
    const bp = await api.blueprint(ws);
    expect.soft(bp.steps.find((s: any) => s.key === 'build').state, 'nothing was built').not.toBe('verified');
    const r = await api.review(ws);
    expect.soft(r.gates, 'no self-test ran').toBeNull();
    await shot('e05-after-denied-designer-reply');
  });

  test('E06 request changes: the note goes back to the designer, the card is superseded, a new card follows', async ({ page, api, signedIn, shot, text, lang }, info) => {
    await signedIn(page);
    const t = (key: string, vars?: Record<string, string | number>) => msg(lang, key, vars);
    const note = lang === 'fa' ? 'لطفاً تغییر بده تا درباره پارکینگ هم پاسخ بدهد، نه فقط ساعت کاری.' : 'Please change it so it also answers about parking instead of only hours.';
    const { ws, approval } = await pendingCard(api, text.cafe, text.build);
    await page.goto(design(ws));
    const card = approvalCard(page);
    await expect(card).toBeVisible({ timeout: 30_000 });
    await card.getByRole('button', { name: t('approval.requestChanges') }).click();
    await card.getByLabel(t('approval.changes.label')).fill(note);
    await shot('e06-request-changes-form');
    await card.getByRole('button', { name: t('approval.changes.send') }).click();
    await expect.soft(page.getByText(t('approval.decision.changes', { label: t('approval.build.label') }))).toBeVisible({ timeout: 15_000 });
    await expect.soft(page.getByLabel('Message your designer'), 'the note is placed in the composer for the client to send').toHaveValue(lang === 'fa' ? /پارکینگ/ : /parking/);
    await expect(page.getByRole('button', { name: t('run.stop'), exact: true })).toHaveCount(0, { timeout: 60_000 });
    expect.soft((await api.approvals()).find(a => a.approval_id === approval.approval_id)?.status ?? 'gone').not.toBe('pending');
    await shot('e06-after-request-changes');
    await sendChat(page, note);
    await expect(page.getByRole('button', { name: t('run.stop'), exact: true })).toHaveCount(0, { timeout: 60_000 });
    await sendChat(page, text.build);
    await expect(approvalCard(page)).toBeVisible({ timeout: 60_000 });
    await shot('e06-new-card-after-changes');
    const next = await api.pendingBuild(ws);
    expect.soft(next, 'a fresh card waits').toBeTruthy();
    expect.soft(next.approval_id).not.toBe(approval.approval_id);
  });

  test('E07 two tabs: the card changed in one tab is stale in the other (409), refreshing shows the new card', async ({ browser, api, signedIn, shot, lang }, info) => {
    only(info, 'desktop-en');
    const { ws, approval } = await pendingCard(api);
    const ctxA = await browser.newContext(info.project.use as any); const ctxB = await browser.newContext(info.project.use as any);
    const A = await ctxA.newPage(); const B = await ctxB.newPage();
    await signedIn(A); await signedIn(B);
    for (const p of [A, B]) { await p.goto(design(ws)); await expect(approvalCard(p)).toBeVisible({ timeout: 30_000 }); }
    // tab A changes who the agent serves: a new revision of the same approval
    await approvalCard(A).getByRole('radio', { name: /Your team/ }).check();
    await expect.poll(async () => (await api.pendingBuild(ws))?.revision, { timeout: 15_000 }).toBeGreaterThan(approval.revision);
    await shot('e07-tab-a-changed', A);
    // tab B still shows the old card: pressing Approve on it is refused as stale
    await approvalCard(B).getByRole('button', { name: 'Approve and build' }).click();
    await expect.soft(B.getByText(/This approval changed/), 'a stale card says so').toBeVisible({ timeout: 15_000 });
    await shot('e07-tab-b-stale-409', B);
    expect.soft((await api.pendingBuild(ws))?.status, 'nothing was approved by the stale click').toBe('pending');
    // tab B changes the audience with a stale expected revision: refused as well
    await B.reload(); await expect(approvalCard(B)).toBeVisible({ timeout: 30_000 });
    await approvalCard(A).getByRole('radio', { name: /Your customers/ }).check();           // A moves it on again
    await expect.poll(async () => JSON.parse((await api.pendingBuild(ws)).description).card.audience.value, { timeout: 15_000 }).toBe('customer');
    // B's view is one choice behind (it shows "Your team"; the host is at "Your customers" since A's second change). Pressing the value B already
    // shows changes nothing (a chosen radio is not a new choice), so B picks the other one: its expected revision is stale.
    await approvalCard(B).getByRole('radio', { name: /Your customers/ }).check();
    await expect.soft(B.getByRole('alert').first(), 'a choice made on a stale card says the card changed').toContainText(/changed since you opened it|can no longer be approved|saved/i, { timeout: 15_000 });
    await shot('e07-tab-b-stale-choice', B);
    await B.getByRole('button', { name: 'Refresh approval' }).click().catch(() => undefined);
    await ctxA.close(); await ctxB.close();
  });

  test('E08 the network drops while the refresh route is called', async ({ page, api, signedIn, shot, text, lang }, info) => {
    await signedIn(page);
    const t = (key: string, vars?: Record<string, string | number>) => msg(lang, key, vars);
    const { ws, approval } = await pendingCard(api, text.cafe, text.build);
    await page.goto(design(ws));
    const card = approvalCard(page);
    await expect(card).toBeVisible({ timeout: 30_000 });
    const team = new RegExp(t('buildcard.audience.internal'));
    await page.route('**/composition/build-card/refresh', route => route.abort('connectionfailed'));
    await card.getByRole('radio', { name: team }).check();
    await expect.soft(card.getByRole('alert'), 'the choice is saved but the card could not be updated: said plainly').toContainText(t('buildcard.refresh.failed'), { timeout: 15_000 });
    await expect.soft(card.getByRole('button', { name: t('buildcard.approve') }), 'the old card must not be approvable while its refresh is unknown').toBeDisabled();
    await card.getByRole('alert').scrollIntoViewIfNeeded();
    await shot('e08-refresh-dropped');
    expect.soft((await api.pendingBuild(ws)).revision, 'the host never saw the refresh').toBe(approval.revision);
    await page.unroute('**/composition/build-card/refresh');
    const pressed = Date.now();
    await card.getByRole('button', { name: t('approval.refresh') }).click();
    // "Refresh approval" asks the refresh route again (D10): the host prepares the card for the saved choice and the card can be approved.
    // The wait is a poll, not a pause: how long the way out takes is part of what is measured.
    const hostMatches = await expect.poll(async () => JSON.parse((await api.pendingBuild(ws)).description).card.audience.value, { timeout: 30_000, intervals: [500] })
      .toBe('internal').then(() => true, () => false);
    const approvable = await expect(card.getByRole('button', { name: t('buildcard.approve') })).toBeEnabled({ timeout: 30_000 }).then(() => true, () => false);
    const took = Date.now() - pressed;
    await shot('e08-after-refresh-approval-pressed');
    test.info().annotations.push({ type: 'after Refresh approval', description: JSON.stringify({ hostCardMatchesSavedChoice: hostMatches, approveEnabled: approvable, msToRecover: took }) });
    expect.soft(hostMatches && approvable, 'after "Refresh approval" the card matches the saved choice and can be approved (else a dead end)').toBe(true);
    expect.soft(took, 'the way out of a dropped refresh takes under 10 s').toBeLessThan(10_000);
  });

  test('E09 a failed audience save (offline PUT) leaves the card as it was and says so', async ({ page, api, signedIn, shot, text, lang }, info) => {
    await signedIn(page);
    const t = (key: string, vars?: Record<string, string | number>) => msg(lang, key, vars);
    const { ws, approval } = await pendingCard(api, text.cafe, text.build);
    await page.goto(design(ws));
    const card = approvalCard(page);
    await expect(card).toBeVisible({ timeout: 30_000 });
    await page.route('**/composition/audience', route => route.request().method() === 'PUT' ? route.abort('connectionfailed') : route.continue());
    await card.getByRole('radio', { name: new RegExp(t('buildcard.audience.internal')) }).check();
    await expect.soft(card.getByRole('alert')).toContainText(t('buildcard.failed.audience'), { timeout: 15_000 });
    await expect.soft(card.getByRole('button', { name: t('buildcard.approve') })).toBeEnabled();
    expect.soft((await api.pendingBuild(ws)).revision, 'nothing changed on the host').toBe(approval.revision);
    await shot('e09-audience-save-failed');
  });

  test('E10 very long names: a 128-character agent name, a 120-character document name, a long unbroken purpose', async ({ page, api, signedIn, shot }, info) => {
    only(info, 'desktop-en', 'phone-en');
    await signedIn(page);
    const longName = 'Blue-Door-Cafe-Customer-Questions-' + 'x'.repeat(94);
    const doc = cafeDocument('en', 'q'.repeat(130) + '.md');
    const ws = await api.createWorkspace();
    await api.design(ws, 'A' .repeat(190));                                            // a purpose with no break opportunity
    await api.ingest(ws, doc);
    await api.design(ws, 'Please change the draft so it uses the document.');
    await api.askBuild(ws);
    expect((await api.put(`/api/workspaces/${ws}/name`, { name: longName })).status() < 500).toBe(true);
    await page.goto('/');
    await page.getByRole('button', { name: /^Rename/ }).first().click().catch(() => undefined);
    const rename = page.getByLabel('Agent name');
    if (await rename.isVisible().catch(() => false)) { await rename.fill(longName); await page.getByRole('button', { name: 'Save name' }).click(); await page.waitForTimeout(800); }
    await shot('e10-long-name-home');
    expect.soft(await noOverflow(page), 'Home does not scroll sideways with a 128-char name').toBe(true);
    await page.goto(design(ws));
    const card = approvalCard(page);
    await expect(card).toBeVisible({ timeout: 30_000 });
    await shot('e10-long-name-design-page');
    expect.soft(await noOverflow(page), 'the design page does not scroll sideways').toBe(true);
    await card.scrollIntoViewIfNeeded();
    expect.soft(await card.evaluate(n => n.scrollWidth <= n.clientWidth + 1), 'the build card holds its long purpose and long document name inside itself').toBe(true);
    await shotTall(shot, 'e10-long-names-build-card', card);
  });

  test('E11 Persian names: an agent, a document and a purpose in Persian inside an English page', async ({ page, api, signedIn, shot }, info) => {
    only(info, 'desktop-en', 'phone-en');
    await signedIn(page);
    const ws = await api.createWorkspace();
    await api.design(ws, 'Customers of my cafe ask many questions. کافه در آبی: ساعت کاری، ارسال و بازگرداندن سفارش');
    await api.ingest(ws, cafeDocument('fa', 'منوی-کافه-در-آبی.md'));
    await api.design(ws, 'Please change the draft so it uses the document.');
    await api.askBuild(ws);
    await api.put(`/api/workspaces/${ws}/name`, { name: 'کافه در آبی' });
    await page.goto('/');
    await page.getByRole('button', { name: /^Rename/ }).first().click();
    await page.getByLabel('Agent name').fill('کافه در آبی'); await page.getByRole('button', { name: 'Save name' }).click();
    await expect(page.getByRole('link', { name: 'کافه در آبی' }).first()).toBeVisible({ timeout: 15_000 });
    await shot('e11-persian-agent-name-home');
    await page.goto(design(ws));
    const card = approvalCard(page);
    await expect(card).toBeVisible({ timeout: 30_000 });
    const item = card.locator('.build-part').filter({ hasText: /Knowledge it reads/ }).locator('li').first();
    await expect.soft(item).toContainText('منوی-کافه-در-آبی.md');
    expect.soft(await item.evaluate(n => getComputedStyle(n).direction), 'a Persian name reads right to left').toBe('rtl');
    await shotTall(shot, 'e11-persian-names-build-card', card);
    expect.soft(await noOverflow(page)).toBe(true);
    await shot('e11-persian-names-breadcrumb');
  });

  test('E18 a purpose the designer wrote as "S1: ..." (the live runs do) reads plainly on the card', async ({ page, api, gw, signedIn, shot }, info) => {
    only(info, 'desktop-en');
    await signedIn(page);
    await gw.set({ s1_prefix: true });
    const { ws, approval } = await pendingCard(api);
    const purpose = JSON.parse(approval.description).card.purpose as string;
    await page.goto(design(ws));
    const card = approvalCard(page);
    await expect(card).toBeVisible({ timeout: 30_000 });
    await shot('e18-purpose-with-s1-prefix', card.locator('.build-part').first());
    expect.soft(purpose, 'the host sends the purpose without the designer\'s "S1:" label').not.toMatch(/^S\d+:/);
    await expect.soft(card.getByLabel('What it is for')).not.toContainText(/^\s*S1:/);
  });

  test('E12 no knowledge: the card says None, and nothing is invented', async ({ page, api, signedIn, shot, text, lang }, info) => {
    await signedIn(page);
    const t = (key: string, vars?: Record<string, string | number>) => msg(lang, key, vars);
    const { ws, approval } = await pendingCard(api, text.cafe, text.build);
    expect(JSON.parse(approval.description).card.knowledge_sources).toEqual([]);
    await page.goto(design(ws));
    const card = approvalCard(page);
    await expect(card).toBeVisible({ timeout: 30_000 });
    await expect.soft(card.getByLabel(t('buildcard.knowledge'))).toContainText(t('buildcard.none'));
    await expect.soft(card.getByLabel(t('buildcard.connections'))).toContainText(t('buildcard.none'));
    await pane(page, 'agent');
    await expect.soft(page.locator('#blueprint-knowledge')).toHaveAttribute('data-state', 'not_started');
    await shot('e12-no-knowledge-blueprint');
    await pane(page, 'chat');
    await shotTall(shot, 'e12-no-knowledge-build-card', card);
  });
});

// E19 ("Find pages" with an unreadable address) is retired: the website address field left the Design pane when the brain's own page-choice
// card (05.59) replaced the page picker. The unreadable-address words are the host's own (hosts/brain_knowledge_cards.py, 422/502), tested
// in tests/hosts/test_brain_intake_tools_native.py; the card itself is tested in ui/e2e/page-choice.spec.ts and tests/hosts/test_page_choice*.py.

test.describe('many sources (the limit is 100)', () => {
  test('E13 100 documents: all named on the card; 101 is refused by the host', async ({ page, api, gw, signedIn, shot }, info) => {
    only(info, 'desktop-en');
    test.setTimeout(1_500_000);
    await signedIn(page);
    const ws = await api.createWorkspace();
    await api.design(ws, CAFE);
    const docs = Array.from({ length: 101 }, (_, k) => ({ name: `faq-${String(k + 1).padStart(3, '0')}.md`, mimeType: 'text/markdown',
      buffer: Buffer.from(`# Question ${k + 1}\n\nAnswer number ${k + 1} about the cafe.\n`) }));
    await api.ingestMany(ws, docs);
    const index = await api.json(`/api/workspaces/${ws}/designer/knowledge`);
    expect.soft((index.jobs as any[]).filter(j => j.state === 'complete').length, 'all 101 documents were read').toBe(101);
    // 101 sources: the host's own limit (MAX_AGENT_SOURCES = 100) refuses the design, and the draft stays as it was
    await gw.set({ source_limit: 101 });
    const refusedRun = await api.send(ws, 'Please change the draft so it uses the documents.');
    await api.wait(refusedRun);
    const draft101 = JSON.stringify(await api.json(`/api/workspaces/${ws}/blueprint`));
    await page.goto(design(ws));
    await expect.soft(page.getByText(/could not save the draft|too many|at most 100/i).first(), 'the 101-source design is refused in plain words').toBeVisible({ timeout: 30_000 });
    await page.getByText(/could not save the draft|too many|at most 100/i).first().scrollIntoViewIfNeeded();
    await shot('e13-101-sources-refused');
    // 100 sources: accepted, every name is on the card
    await gw.set({ source_limit: 100 });
    const waits = [await sendChat(page, 'Please change the draft so it uses the documents.', 'button', 180_000)];
    await expect(page.getByRole('button', { name: 'Stop', exact: true })).toHaveCount(0, { timeout: 90_000 });
    waits.push(await sendChat(page, BUILD, 'button', 180_000));
    // the composer is off while the saved conversation (101 documents read) is read again: how long is that for a person?
    test.info().annotations.push({ type: 'Send was off for (ms) before each message', description: waits.join(', ') });
    expect.soft(Math.max(...waits), 'Send comes back within 30 s of the reply ending, also with 101 documents read').toBeLessThan(30_000);
    const card = approvalCard(page);
    await expect(card).toBeVisible({ timeout: 90_000 });
    const listed = JSON.parse((await api.pendingBuild(ws)).description).card.knowledge_sources as string[];
    expect.soft(listed.length, 'the host lists exactly 100 sources').toBe(100);
    await expect.soft(card.getByLabel('Knowledge it reads').locator('li')).toHaveCount(100);
    expect.soft(await noOverflow(page)).toBe(true);
    await card.scrollIntoViewIfNeeded();
    await shotTall(shot, 'e13-100-sources-build-card', card);
    await pane(page, 'agent');
    await shot('e13-100-sources-blueprint');
    expect(draft101.length).toBeGreaterThan(0);
  });
});

test.describe('keyboard, ids, layout', () => {
  test('E14 keyboard only: Home to a built agent without a mouse; Esc never denies', async ({ page, api, signedIn, shot, text }, info) => {
    only(info, 'desktop-en');
    await signedIn(page);
    await page.goto('/');
    await page.waitForLoadState('networkidle');                                // Enter before the agent list has loaded is silently ignored (see the report)
    await page.waitForTimeout(1500);
    // Tab from the top of the page to the composer, write, send with Enter
    for (let i = 0; i < 12; i++) { await page.keyboard.press('Tab'); if (await page.getByLabel('Talk to your designer').evaluate(n => n === document.activeElement)) break; }
    expect.soft(await page.getByLabel('Talk to your designer').evaluate(n => n === document.activeElement), 'the composer is reachable by Tab').toBe(true);
    await page.keyboard.type(text.cafe);
    await page.keyboard.press('Enter');
    await page.waitForURL(/\/agent\/design\?brain_run=/, { timeout: 30_000 });
    const ws = /ws_[0-9a-f]{12}/.exec(page.url())![0];
    await expect(page.getByRole('button', { name: 'Stop', exact: true })).toHaveCount(0, { timeout: 90_000 });
    await page.getByLabel('Message your designer').focus();
    await sendChat(page, text.build, 'enter');
    const card = approvalCard(page);
    await expect(card).toBeVisible({ timeout: 60_000 });
    // radio groups by arrow keys; Escape closes the card but decides nothing
    await card.getByRole('radio', { name: /Your customers/ }).focus();
    await page.keyboard.press('ArrowDown');
    await expect.soft(card.getByRole('radio', { name: /Your team/ }), 'an arrow key moves the audience choice').toBeChecked({ timeout: 15_000 });
    const rev0 = (await api.pendingBuild(ws)).revision;
    await expect.poll(async () => JSON.parse((await api.pendingBuild(ws)).description).card.audience.value, { timeout: 15_000 }).toBe('internal');
    await expect.poll(async () => (await api.pendingBuild(ws)).revision, { message: 'the card was prepared again', timeout: 15_000 }).toBeGreaterThanOrEqual(rev0);
    await page.waitForTimeout(1500);                                                       // the refreshed card replaces the old one on screen
    await approvalCard(page).getByRole('radio', { name: /Your team/ }).focus();
    await page.keyboard.press('ArrowUp');                                                  // back to customers: the self-test below composes a customer agent
    await expect.poll(async () => JSON.parse((await api.pendingBuild(ws)).description).card.audience.value, { timeout: 15_000 }).toBe('customer');
    await page.waitForTimeout(1500);
    await approvalCard(page).getByRole('button', { name: 'Approve and build' }).focus();
    await shot('e14-keyboard-focus-on-approve');
    await page.keyboard.press('Escape');
    await expect.soft(page.getByRole('button', { name: 'Review requested action' }), 'Escape closes the card to one button').toBeVisible();
    expect.soft((await api.pendingBuild(ws))?.status, 'Escape never denies').toBe('pending');
    await page.getByRole('button', { name: 'Review requested action' }).press('Enter');
    await expect(approvalCard(page)).toBeVisible();
    await approvalCard(page).getByRole('button', { name: 'Approve and build' }).focus();
    await page.keyboard.press('Enter');
    await expect.soft(page.getByText('You approved building your agent.')).toBeVisible({ timeout: 20_000 });
    await shot('e14-keyboard-approved');
    const focused = await page.evaluate(() => document.activeElement?.tagName);
    expect.soft(focused, 'focus is somewhere sensible after the decision, not lost').not.toBe('BODY');
  });

  test('E15 no raw ids anywhere a person reads (05.24), Simple view', async ({ page, api, signedIn, shot }, info) => {
    only(info, 'desktop-en');
    await signedIn(page);
    const { ws } = await pendingCard(api);
    const pages = ['/', '/inbox', design(ws), `/workspaces/${ws}/agent/try`, `/workspaces/${ws}/agent/knowledge`, `/workspaces/${ws}/agent/tools`,
      `/workspaces/${ws}/agent/quality`, `/workspaces/${ws}/agent/versions`];
    const found: Record<string, string[]> = {};
    for (const url of pages) {
      await page.goto(url); await page.waitForTimeout(1500);
      const ids = rawIds(await visibleText(page));
      if (ids.length) found[url.replace(ws, '<workspace>')] = ids;
    }
    await page.goto('/inbox'); await page.waitForTimeout(1500); await shot('e15-inbox-with-a-build-card');
    expect.soft(await visibleText(page), 'the Inbox says in plain words what waits (no JSON of the approval)').not.toMatch(/\{"[a-z_]+":/);
    await page.goto(design(ws)); await page.waitForTimeout(800); await shot('e15-design-page-for-id-sweep');
    expect.soft(found, 'raw ids visible in Simple view, per page').toEqual({});
  });

  test('E16 phone layout: no sideways scroll on the journey pages', async ({ page, api, signedIn, shot }, info) => {
    only(info, 'phone-en', 'phone-fa');
    await signedIn(page);
    const { ws } = await pendingCard(api);
    const pages: [string, string][] = [['home', '/'], ['inbox', '/inbox'], ['design', design(ws)], ['try', `/workspaces/${ws}/agent/try`],
      ['knowledge', `/workspaces/${ws}/agent/knowledge`], ['quality', `/workspaces/${ws}/agent/quality`], ['versions', `/workspaces/${ws}/agent/versions`]];
    const wide: string[] = [];
    for (const [name, url] of pages) {
      await page.goto(url); await page.waitForTimeout(1500);
      if (!(await noOverflow(page))) wide.push(name);
      await shot(`e16-phone-${name}`);
    }
    await page.goto(design(ws)); await pane(page, 'agent'); await page.waitForTimeout(500);
    if (!(await noOverflow(page))) wide.push('design (agent pane)');
    await shot('e16-phone-design-agent-pane');
    expect.soft(wide, 'pages that scroll sideways at 390px').toEqual([]);
    const nav = page.getByRole('navigation', { name: 'Phone navigation' });
    await expect.soft(nav, 'the phone bottom bar is there').toBeVisible();
  });

  test('E17 Persian layout of the pages (05.57): Home, Design, Inbox', async ({ page, api, signedIn, shot }, info) => {
    only(info, 'desktop-fa', 'phone-fa');
    await signedIn(page);
    const { ws } = await pendingCard(api, CAFE_FA, BUILD_FA);
    for (const [name, url] of [['home', '/'], ['inbox', '/inbox'], ['design', design(ws)]] as const) {
      await page.goto(url); await page.waitForTimeout(1500);
      await shot(`e17-persian-${name}`);
      expect.soft(await noOverflow(page), `${name}: no sideways scroll in Persian`).toBe(true);
    }
    const card = approvalCard(page);
    await page.goto(design(ws));
    await expect(card).toBeVisible({ timeout: 30_000 });
    expect.soft(await card.evaluate(n => getComputedStyle(n).direction), 'the approval card is right to left').toBe('rtl');
    await shotTall(shot, 'e17-persian-build-card', card);
    // 05.57: Studio's Simple view is in Persian. Which of its own words are still English on the design page and Home?
    const english = ['Your designer', 'Mode for the next run', 'Attach files', 'Message your designer', 'Your agents', 'Talk to your designer', 'Talk'];
    const stillEnglish: string[] = [];
    for (const [url, words] of [['/', ['Your agents', 'Talk to your designer']], [design(ws), english.slice(0, 3).concat(['Talk'])]] as const) {   // slice 5: the first tab is Talk
      await page.goto(url); await page.waitForTimeout(1500);
      const body = await visibleText(page);
      for (const w of words) if (body.includes(w)) stillEnglish.push(`${url === '/' ? 'Home' : 'Design'}: ${w}`);
    }
    expect.soft(stillEnglish.join('; '), 'Studio words still in English on a Persian page (05.57)').toBe('');
    await page.goto(design(ws));
    const dirs = await page.evaluate(() => ({ html: document.documentElement.dir || 'ltr', lang: document.documentElement.lang,
      main: getComputedStyle(document.querySelector('main')!).direction, header: getComputedStyle(document.querySelector('header')!).direction }));
    test.info().annotations.push({ type: 'directions', description: JSON.stringify(dirs) });
  });
});
