/** Lane A: the DESIGNER JOURNEY, step by step, at desktop (1440x900) and phone (390x844) width, in English and Persian (RTL).
 *
 * One test per project; its steps are independent (a failed step is recorded and the next still runs): Home -> first message ->
 * streaming design chat with tool cards -> knowledge -> the single build card (default labels, change audience and profile, refresh,
 * the old card refused) -> approval -> tiles update without a reload -> self-test result -> Go live -> the Quality tab -> Advanced
 * Checks -> Inbox. Screenshots are `<step>__<project>.png`; the step results are written to `journey/<project>.json`.
 * Needs the stack from `tests_e2e/e2e_a/stack.sh up base` (the build-card refresh route is in the tree since 5bb109d7). */
import { test, expect, msg, pane, rawIds, visibleText, cafeDocument, shotTall, sendChat, Journey, type Page } from './lib';

const approvalCard = (page: Page) => page.getByRole('region', { name: /^(Approval request|درخواست تأیید)$/ });

test('designer journey', async ({ page, api, gw, signedIn, shot, text, lang, watch }, info) => {
  test.setTimeout(900_000);
  const j = new Journey(info, () => page);
  const S: Record<string, any> = {};
  await signedIn(page);
  // Studio redesign slice 3: the blueprint and the review panel this journey watches are Advanced-view information now; every
  // decision (the build card, Go live) is a card in the conversation, in both views.
  await page.addInitScript(() => {
    const read = Storage.prototype.getItem;
    Storage.prototype.getItem = function (key: string) { const stored = read.call(this, key); return stored === null && key.startsWith('agentogami:view:') ? 'advanced' : stored; };
  });
  const t = (key: string, vars?: Record<string, string | number>) => msg(lang, key, vars);
  const goLiveCard = () => page.getByRole('region', { name: 'Go live', exact: true });

  await j.step('J01 Home: composer, examples; a visit creates nothing', async () => {
    const before = (await api.workspaces()).length;
    await page.goto('/');
    await expect(page.getByRole('heading', { name: t('home.title'), level: 1 })).toBeVisible();
    const box = page.getByLabel(t('home.describe'));
    await expect.soft(box).toBeVisible();
    await expect.soft(page.getByRole('button', { name: t('home.send'), exact: true })).toBeDisabled();       // nothing to send yet
    await shot('j01-home-composer');
    await page.getByRole('button', { name: t('home.example.help') }).click();                          // an example fills the box ...
    await expect.soft(box).toHaveValue(t('home.example.helpText'));
    expect.soft(new URL(page.url()).pathname, 'an example never sends').toBe('/');                     // ... and sends nothing
    await shot('j02-home-example-filled');
    await box.fill('');
    await page.goto('/new'); await page.waitForTimeout(500); await page.goto('/');
    expect.soft((await api.workspaces()).length, 'visiting Home and /new creates no workspace (05.24)').toBe(before);
    expect.soft(rawIds(await visibleText(page)).join('; '), 'no raw ids on Home').toBe('');
    await shot('j03-home-after-visits');
  });

  await j.step('J02 first message creates the agent and opens Design', async () => {
    const before = (await api.workspaces()).length;
    await gw.set({ stream_delay_s: 0.4, first_token_delay_s: 1.5 });
    await page.goto('/');
    await page.getByLabel(t('home.describe')).fill(text.cafe);
    await page.getByRole('button', { name: t('home.send'), exact: true }).click();
    await page.waitForURL(/\/workspaces\/ws_[0-9a-f]{12}\/agent\/design\?brain_run=run_[0-9a-f]{32}/, { timeout: 30_000 });
    S.ws = /ws_[0-9a-f]{12}/.exec(page.url())![0];
    expect.soft((await api.workspaces()).length, 'the first message creates exactly one workspace').toBe(before + 1);
    await expect.soft(page.getByRole('region', { name: 'Your message' }).first(),
      'the client\'s own first message is on screen while the designer works').toContainText(text.cafe.slice(0, 40), { timeout: 5000 });
    await shot('j04-design-opened-busy');
  });

  await j.step('J03 design chat streams live: busy, Stop, tool cards, one saved reply', async () => {
    const stop = page.getByRole('button', { name: t('run.stop'), exact: true });
    await expect(stop).toBeVisible();
    await expect.soft(page.getByLabel('Run activity')).toContainText('·');                      // the step in words, then the elapsed time
    const summary = page.locator('.run-activity-details summary');
    await expect(summary).toBeVisible({ timeout: 30_000 });                       // tool.started / tool.completed frames arrived
    await shot('j05-design-tool-card-collapsed');
    await summary.click();
    await expect.soft(page.getByRole('list', { name: 'Tool activity' }).getByRole('listitem').first()).toBeVisible();
    await shot('j06-design-tool-card-expanded');
    await expect.poll(async () => (await page.getByRole('region', { name: 'Designer response' }).last().innerText()).length,
      { message: 'some of the reply is on screen before the end', timeout: 30_000 }).toBeGreaterThan(80);
    await expect.soft(stop, 'still busy mid-reply').toBeVisible();
    await shot('j07-design-streaming-midreply');
    await expect(stop).toHaveCount(0, { timeout: 60_000 });
    await page.waitForTimeout(1000);
    const drafted = lang === 'fa' ? 'پیش‌نویس عامل شما آماده است' : 'I have drafted your agent';
    expect.soft(await page.getByText(drafted).count(), 'the final reply is shown once (live copy and saved copy never both)').toBe(1);
    await shot('j08-design-drafted-chat');
    await gw.set({ stream_delay_s: 0, first_token_delay_s: 0 });
  });

  await j.step('J04 blueprint follows records: purpose drafted; the changes card', async () => {
    await pane(page, 'agent');
    await expect.soft(page.locator('#blueprint-purpose')).toHaveAttribute('data-state', 'drafted');
    await expect.soft(page.locator('#blueprint-knowledge')).toHaveAttribute('data-state', 'not_started');
    await shot('j09-design-blueprint-after-draft');
    await pane(page, 'chat');
    const changes = page.getByRole('region', { name: 'Blueprint changes' });
    if (await changes.isVisible().catch(() => false)) {
      await changes.getByRole('button', { name: t('agent.changes.review') }).click(); await page.waitForTimeout(600);
      await shot('j10-design-review-changes-clicked');
    }
    expect.soft(rawIds(await visibleText(page)).join('; '), 'no raw ids on the design page (05.24)').toBe('');
  });

  await j.step('J05 knowledge: add a document; it is read; the draft and the tile name it', async () => {
    await pane(page, 'agent');
    const doc = cafeDocument(lang); S.doc = doc.name;
    await shot('j11-knowledge-before-upload');
    await page.getByLabel(t('knowledge.addDocument')).setInputFiles(doc);
    await expect(page.getByRole('region', { name: 'Knowledge read so far' })).toContainText(/Read|خوانده/, { timeout: 90_000 });
    await shot('j12-knowledge-read-card');
    await pane(page, 'chat');
    await expect(page.getByRole('button', { name: t('run.stop'), exact: true })).toHaveCount(0, { timeout: 90_000 });
    await expect.soft(page.getByText(doc.name, { exact: false }).first(), 'the designer says which document it read').toBeVisible({ timeout: 30_000 });
    await sendChat(page, lang === 'fa' ? 'لطفاً پیش‌نویس را تغییر بده تا از سند استفاده کند.' : 'Please change the draft so it uses the document.');
    await expect(page.getByRole('button', { name: t('run.stop'), exact: true })).toHaveCount(0, { timeout: 90_000 });
    await expect.poll(async () => (await api.blueprint(S.ws)).tiles.find((x: any) => x.key === 'knowledge').state, { timeout: 30_000 }).not.toBe('not_started');
    await pane(page, 'agent');
    await expect.soft(page.locator('#blueprint-knowledge')).toContainText(doc.name);
    await shot('j13-knowledge-tile-names-the-document');
  });

  await j.step('J06 the single build card: purpose, audience, what it does alone, knowledge by name, connections, self-test limit', async () => {
    await pane(page, 'chat');
    await sendChat(page, text.build);
    const card = approvalCard(page);
    await expect(card).toBeVisible({ timeout: 60_000 });
    await card.scrollIntoViewIfNeeded();
    const pending = await api.pendingBuild(S.ws);
    expect(pending, 'one pending build approval').toBeTruthy();
    S.approvalId = pending.approval_id; S.rev0 = pending.revision;
    const inner = card.locator('.build-card');
    await expect.soft(card.getByRole('heading', { name: t('buildcard.title') })).toBeVisible();
    await expect.soft(inner.getByLabel(t('buildcard.purpose'))).toContainText(text.cafe.slice(0, 40));
    await expect.soft(inner.getByLabel(t('buildcard.knowledge'))).toContainText(S.doc);
    await expect.soft(inner.getByLabel(t('buildcard.connections'))).toContainText(t('buildcard.none'));
    await expect.soft(inner.getByLabel(t('buildcard.cap'))).toContainText('1.00');
    // P9: what the client has not chosen says so. The audience is the host's default ("(default)"); this design needs "act with approval"
    // (it has no tool the host can run alone), so the profile says "(Needed by this design)" instead of "(default)".
    const marks = async () => { const text = await inner.innerText(); return { dflt: text.split(`(${t('buildcard.default')})`).length - 1, needed: text.split(`(${t('buildcard.needed')})`).length - 1 }; };
    expect.soft(await marks(), 'audience "(default)", profile "(Needed by this design)"').toEqual({ dflt: 1, needed: 1 });
    await expect.soft(card.getByRole('button', { name: t('buildcard.approve') })).toBeEnabled();
    await expect.soft(card.getByRole('button', { name: t('approval.deny') })).toBeEnabled();
    await expect.soft(card.getByRole('button', { name: t('approval.requestChanges') })).toBeEnabled();
    expect.soft(rawIds(await card.innerText()).join('; '), 'no raw ids on the build card (05.24)').toBe('');
    expect.soft(await card.innerText(), 'the purpose line shows no "S1:" label').not.toMatch(/^\s*S1:/m);
    expect.soft(await inner.evaluate(n => getComputedStyle(n).direction), 'card direction follows the language').toBe(lang === 'fa' ? 'rtl' : 'ltr');
    expect.soft(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth + 1), 'no sideways page scroll').toBe(true);
    await shotTall(shot, 'j14-build-card', card);
  });

  await j.step('J07 change the audience on the card: a new revision, the card refreshes, Approve works, the old card is refused', async () => {
    const card = approvalCard(page);
    await card.scrollIntoViewIfNeeded();
    const refresh = page.waitForResponse(r => r.url().includes('/composition/build-card/refresh') && r.request().method() === 'POST');
    await card.getByRole('radio', { name: new RegExp(t('buildcard.audience.internal')) }).check();
    const answer = await refresh;
    expect.soft(answer.status(), 'the refresh route answers').toBe(200);
    await expect.poll(async () => (await api.pendingBuild(S.ws))?.revision, { timeout: 15_000 }).toBeGreaterThan(S.rev0);
    const now = await api.pendingBuild(S.ws);
    expect.soft(now.approval_id, 'same approval, next revision').toBe(S.approvalId);
    expect.soft(JSON.parse(now.description).card.audience, 'the new card holds the chosen audience').toMatchObject({ value: 'internal', default: false });
    await expect.soft(card.getByRole('radio', { name: new RegExp(t('buildcard.audience.internal')) })).toBeChecked();
    await expect.soft(card.getByRole('button', { name: t('buildcard.approve') }), 'Approve works after the refresh').toBeEnabled();
    { const text = await card.locator('.build-card').innerText();
      expect.soft({ dflt: text.split(`(${t('buildcard.default')})`).length - 1, needed: text.split(`(${t('buildcard.needed')})`).length - 1 },
        'the audience was chosen: only the profile still carries a label, "(Needed by this design)"').toEqual({ dflt: 0, needed: 1 }); }
    const old = await api.decide({ approval_id: S.approvalId, revision: S.rev0 }, 'approve');
    expect.soft(old.status(), 'the OLD card (old revision) cannot be approved').toBe(409);
    await shotTall(shot, 'j15-build-card-audience-changed', card);
    // back to "your customers" (an explicit choice now): an internal agent needs the code sandbox, which this offline stack does not have,
    // so the self-test below could not compose it (see the report); the card must follow this second change as well
    const back = page.waitForResponse(r => r.url().includes('/composition/build-card/refresh') && r.request().method() === 'POST');
    await card.getByRole('radio', { name: new RegExp(t('buildcard.audience.customer')) }).check();
    expect.soft((await back).status()).toBe(200);
    await expect.poll(async () => JSON.parse((await api.pendingBuild(S.ws)).description).card.audience, { timeout: 15_000 }).toMatchObject({ value: 'customer', default: false });
    S.rev1 = (await api.pendingBuild(S.ws)).revision;
    expect.soft(S.rev1, 'two changes, two later revisions').toBeGreaterThan(now.revision);
    await expect.soft(card.getByRole('button', { name: t('buildcard.approve') })).toBeEnabled();
  });

  await j.step('J08 change the profile on the card: refreshed again (or refused in plain words); going back to "acts" restores an approvable card', async () => {
    const card = approvalCard(page);
    const refresh = page.waitForResponse(r => r.url().includes('/composition/build-card/refresh') && r.request().method() === 'POST');
    await card.getByRole('radio', { name: new RegExp(t('buildcard.profile.assist')) }).check();
    const answer = await refresh;
    S.profileStatus = answer.status();
    if (answer.status() === 200) {
      const state = await api.pendingBuild(S.ws);
      expect.soft(state.revision, 'a later revision').toBeGreaterThan(S.rev1);
      expect.soft(JSON.parse(state.description).card.profile, 'the card holds the chosen profile').toMatchObject({ value: 'assist', default: false });
      await expect.soft(card.getByRole('button', { name: t('buildcard.approve') })).toBeEnabled();
      const left = await card.locator('.build-card').innerText();
      expect.soft(left, 'no "(default)" label is left').not.toContain(`(${t('buildcard.default')})`);
      expect.soft(left, 'a profile the client chose carries no "(Needed by this design)" label').not.toContain(`(${t('buildcard.needed')})`);
    } else {
      // "suggests" cannot build this design: the host refuses to prepare the card (409). The card must say so and must not be approvable.
      await expect.soft(card.getByRole('alert')).toBeVisible({ timeout: 10_000 });
      await expect.soft(card.getByRole('button', { name: t('buildcard.approve') }), 'a card whose choice cannot be built is not approvable').toBeDisabled();
    }
    await shotTall(shot, 'j16-build-card-profile-changed', card);
    const back = page.waitForResponse(r => r.url().includes('/composition/build-card/refresh') && r.request().method() === 'POST');
    await card.getByRole('radio', { name: new RegExp(t('buildcard.profile.act')) }).check();   // back to "acts" so the build can run
    expect.soft((await back).status(), 'choosing "acts" again re-prepares the card').toBe(200);
    await expect.poll(async () => JSON.parse((await api.pendingBuild(S.ws)).description).card.profile.value, { timeout: 15_000 }).toBe('act');
    await expect.soft(card.getByRole('button', { name: t('buildcard.approve') })).toBeEnabled({ timeout: 15_000 });
    await shot('j16b-build-card-back-to-acts');
  });

  await j.step('J09 approve: one click; the tiles move without a reload', async () => {
    const card = approvalCard(page);
    await page.evaluate(() => { (window as unknown as Record<string, unknown>).__e2eMarker = 1; });
    await card.scrollIntoViewIfNeeded();
    await card.getByRole('button', { name: t('buildcard.approve') }).click();
    await expect.soft(page.getByText(t('approval.decision.build', { label: t('approval.build.label') }))).toBeVisible({ timeout: 20_000 });
    await shot('j17-approved-decision-line');
    await pane(page, 'agent');
    await expect.poll(async () => page.locator('#blueprint-actions').getAttribute('data-state'), { message: 'Actions tile verified after the approval', timeout: 60_000 }).toBe('verified');
    await expect.soft(page.locator('#blueprint-guardrails')).toHaveAttribute('data-state', 'verified');
    await expect.soft(page.locator('#blueprint-model')).toHaveAttribute('data-state', 'verified');
    await expect.soft(page.locator('#blueprint-purpose'), 'the purpose was confirmed on the build card: the tile should be verified').toHaveAttribute('data-state', 'verified');
    expect.soft(await page.evaluate(() => (window as unknown as Record<string, unknown>).__e2eMarker), 'the page was not reloaded').toBe(1);
    expect.soft(await page.getByRole('list', { name: t('blueprint.stages') }).locator('li[data-state="verified"]').count(), 'Describe/Design/Build stages verified').toBeGreaterThanOrEqual(2);
    await shot('j18-blueprint-after-approval');
  });

  await j.step('J10 self-test: "N of M test questions passed"', async () => {
    await pane(page, 'agent');
    const review = page.getByRole('region', { name: 'Review your agent' });
    await review.scrollIntoViewIfNeeded();
    await expect.poll(async () => (await api.review(S.ws)).gates?.of ?? 0, { message: 'the host finished the self-test', timeout: 240_000, intervals: [3000] }).toBeGreaterThan(0);
    // the screen must show the result by itself (no reload): the client is waiting for exactly this
    const shown = lang === 'fa' ? /[\d۰-۹]+ از [\d۰-۹]+ پرسش آزمایشی قبول شد/ : /\d+ of \d+ test questions passed/;
    const live = await expect(review).toContainText(shown, { timeout: 30_000 }).then(() => true, () => false);
    expect.soft(live, 'the review card shows the finished self-test without a reload').toBe(true);
    if (!live) { await shotTall(shot, 'j19-selftest-finished-but-screen-stale', review); await page.reload(); await pane(page, 'agent'); }
    await expect(review).toContainText(shown, { timeout: 30_000 });
    S.result = (lang === 'fa' ? /([\d۰-۹]+ از [\d۰-۹]+ پرسش آزمایشی قبول شد)/ : /(\d+ of \d+ test questions passed)/).exec(await review.innerText())?.[1];
    await review.scrollIntoViewIfNeeded();
    await shotTall(shot, 'j19-selftest-result', review);
    await expect.soft(review.getByRole('link', { name: t('review.seeAll') })).toBeVisible();
    await expect.soft(goLiveCard().getByRole('button', { name: t('review.goLive'), exact: true })).toBeEnabled();   // the decision is the conversation's card
    expect.soft(rawIds(await review.innerText()).join('; '), 'no raw ids in the review card (05.24)').toBe('');
    expect.soft(S.result, 'all test questions pass on the scripted agent').toMatch(lang === 'fa' ? /^([\d۰-۹]+) از \1 / : /^(\d+) of \1 /);
    await pane(page, 'agent');
    await expect.soft(page.locator('#blueprint-purpose').locator('..')).toBeVisible();
    // the blueprint's Test stage must follow the passing report by itself too (a person watching the blueprint, not the review card)
    const testStage = page.getByRole('list', { name: t('blueprint.stages') }).getByRole('listitem').nth(3);
    const stageLive = await expect(testStage).toHaveAttribute('data-state', 'verified', { timeout: 45_000 }).then(() => true, () => false);
    if (!stageLive) await shot('j19c-blueprint-test-stage-stale');
    expect.soft(stageLive, 'the blueprint\'s Test stage turns verified from the passing report without a reload').toBe(true);
    if (!stageLive) { await page.reload(); await pane(page, 'agent'); }
    await expect.soft(testStage, 'after a reload the Test stage is verified').toHaveAttribute('data-state', 'verified');
    await shot('j19d-blueprint-stages-after-selftest');
  });

  await j.step('J11 Go live: one click; delivered', async () => {
    await pane(page, 'chat');
    const card = goLiveCard();
    await card.getByRole('button', { name: t('review.goLive'), exact: true }).click();
    // the card says what the server does with the click: going live, then live with its chat link
    await expect.soft(card.getByRole('heading', { name: /going live|is live|فعال/i }).or(card.getByText(/is live|فعال است/))).toBeVisible({ timeout: 30_000 });
    await shotTall(shot, 'j20-go-live-clicked', card);
    await expect.poll(async () => (await api.review(S.ws)).deliver.clicked, { timeout: 15_000 }).toBe(true);
    await expect.soft(page.getByRole('region', { name: t('blueprint.region') })).toContainText(/Delivered|تحویل داده شد/);
    await shot('j21-blueprint-delivered');
  });

  await j.step('J12 Advanced › Tests (the old Quality tab) lists every test question and answer', async () => {
    await page.goto(`/workspaces/${S.ws}/agent/quality`);   // the old address opens Advanced › Tests
    await expect.soft(page.getByRole('heading', { name: t('advanced.tests'), level: 2, exact: true })).toBeVisible();
    await expect.soft(page.getByLabel('Latest report card')).toBeVisible({ timeout: 30_000 });
    await shot('j22-quality-tab');
    expect.soft(rawIds(await visibleText(page)).join('; '), 'no raw ids on the Quality tab').toBe('');
  });

  await j.step('J13 Advanced Checks: the read-only composition, two choices usable', async () => {
    await page.goto(`/workspaces/${S.ws}/agent/design`);
    await page.getByRole('button', { name: 'User menu' }).click();
    await page.getByLabel('View', { exact: true }).selectOption('advanced');
    await page.keyboard.press('Escape');
    await page.goto(`/workspaces/${S.ws}/agent/checks`);
    const comp = page.getByRole('region', { name: 'Composition check' });
    await expect(comp).toBeVisible({ timeout: 30_000 });
    const choices = comp.getByRole('region', { name: 'Choices for the next build' });
    await expect(choices).toBeVisible({ timeout: 30_000 });
    await expect.soft(comp.getByRole('button', { name: 'Check saved design' }), 'read-only: no Check button').toHaveCount(0);
    await shot('j23-advanced-checks-composition');
    const audience = await api.json(`/api/workspaces/${S.ws}/composition/audience`);
    const other = audience.audience === 'internal' ? 'customer' : 'internal';
    const saved = page.waitForResponse(r => r.url().includes('/composition/audience') && r.request().method() === 'PUT');
    await choices.getByRole('radio', { name: new RegExp(msg('en', `buildcard.audience.${other}`)) }).click();
    expect.soft((await saved).status(), 'the audience choice saves in Advanced Checks').toBe(200);
    const profile = await api.json(`/api/workspaces/${S.ws}/composition/profile`);
    const otherProfile = profile.profile === 'act' ? 'assist' : 'act';
    const savedProfile = page.waitForResponse(r => r.url().includes('/composition/profile') && r.request().method() === 'PUT');
    await choices.getByRole('radio', { name: new RegExp(msg('en', `buildcard.profile.${otherProfile}`)) }).click();
    expect.soft((await savedProfile).status(), 'the profile choice saves in Advanced Checks').toBe(200);
    await expect.soft(choices.getByRole('alert'), 'no waiting card: nothing to say about it').toHaveCount(0);
    expect.soft((await api.json(`/api/workspaces/${S.ws}/composition/audience`)).audience).toBe(other);
    expect.soft((await api.json(`/api/workspaces/${S.ws}/composition/profile`)).profile).toBe(otherProfile);
    await shot('j24-advanced-checks-choices-saved');
    await page.goto(`/workspaces/${S.ws}/agent/design`);
    await page.getByRole('button', { name: 'User menu' }).click();
    await page.getByLabel('View', { exact: true }).selectOption('simple');
    await page.keyboard.press('Escape');
  });

  await j.step('J14 Inbox: the same build card, refreshed inside the Inbox, then denied', async () => {
    const ws2 = await api.createWorkspace(); S.ws2 = ws2;
    await api.design(ws2, text.cafe); await api.askBuild(ws2, text.build);
    const pending = await api.pendingBuild(ws2);
    expect(pending, 'a second build card waits').toBeTruthy();
    await page.goto('/inbox');
    await expect(page.getByRole('heading', { name: t('inbox.title'), level: 1 })).toBeVisible();
    await expect.soft(page.getByText(t('inbox.approvalBadge'))).toBeVisible({ timeout: 15_000 });
    await shot('j25-inbox-list');
    await page.getByRole('button', { name: t('inbox.reviewAction') }).first().click();
    const dialog = page.getByRole('dialog');
    const card = dialog.locator('.build-card');
    await expect(card).toBeVisible();
    await expect.soft(card.getByLabel(t('buildcard.purpose'))).toContainText(text.cafe.slice(0, 40));
    await shot('j26-inbox-build-card');
    const refresh = page.waitForResponse(r => r.url().includes('/composition/build-card/refresh'));
    await card.getByRole('radio', { name: new RegExp(t('buildcard.audience.internal')) }).check();
    expect.soft((await refresh).status(), 'the refresh route answers from the Inbox too').toBe(200);
    await expect.poll(async () => (await api.pendingBuild(ws2))?.revision, { timeout: 15_000 }).toBeGreaterThan(pending.revision);
    await expect.soft(card.getByRole('radio', { name: new RegExp(t('buildcard.audience.internal')) }), 'the Inbox shows the refreshed card').toBeChecked();
    await expect.soft(dialog.getByRole('button', { name: t('buildcard.approve') }), 'Approve works in the Inbox after the refresh').toBeEnabled({ timeout: 15_000 });
    await shot('j27-inbox-card-refreshed');
    await dialog.getByRole('button', { name: t('approval.deny') }).click();
    await expect.soft(dialog.getByText(t('approval.decision.deny', { label: t('approval.build.label') }))).toBeVisible({ timeout: 15_000 });
    await shot('j28-inbox-denied');
  });

  await j.step('J15 the logs: no failed request or console error beyond the known ones', async () => {
    const bad = watch.unexpected();
    expect.soft(bad, 'unexpected console errors or failed requests').toEqual([]);
  });

  j.write();
});
