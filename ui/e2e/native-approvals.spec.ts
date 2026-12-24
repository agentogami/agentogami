import { test, expect, type Page } from '@playwright/test';

const approval = () => ({
  approval_id: 'approval-private-id', op_id: 'operation-private-id', digest: '1'.repeat(64),
  tool_version: '1', requested_by: 'requester-private-id', reviewers: { roles: ['staff'], count: 1 },
  decided_by: null, policy_revision: 2, expires_at: new Date(Date.now() + 60_000).toISOString(),
  revision: 3, status: 'pending', run_id: 'run-private-id', tool: 'orders.refund', description: 'Refund order',
  args: { secret_canary: 'fake-secret-never-render' }, resource_key: 'resource-private-id', allow_for_session: true,
});

test('T05.14 Allow once sends only the native decision and revision; double click commits one line', async ({ page }) => {
  const pending = approval();
  const writes: unknown[] = [];
  let release!: () => void;
  const gate = new Promise<void>(resolve => { release = resolve; });
  await page.route('**/api/approvals**', async route => {
    if (route.request().method() === 'GET') return route.fulfill({ json: [pending] });
    writes.push(route.request().postDataJSON());
    await gate;
    return route.fulfill({ json: { ...pending, status: 'approved', revision: 4, decided_by: 'reviewer-private-id' } });
  });
  await page.goto('/e2e/native-approvals.html');
  await expect(page.getByRole('heading', { name: 'Refund order' })).toBeVisible();
  await page.getByRole('button', { name: 'Allow once', exact: true }).dblclick();
  await expect.poll(() => writes.length).toBe(1);
  await expect(page.getByText('You allowed Refund order once.', { exact: true })).toHaveCount(0);
  expect(writes).toEqual([{ decision: 'approve', revision: 3 }]);
  release();
  await expect(page.getByText('You allowed Refund order once.', { exact: true })).toBeVisible();
  await expect(page.getByRole('button', { name: 'Allow once', exact: true })).toHaveCount(0);
  await expect(page.getByText(/fake-secret-never-render|private-id|11111111111111111111/)).toHaveCount(0);
});

test('T05.14 eligible session grant uses the native decision and confirms its scope', async ({ page }, info) => {
  const pending = approval();
  const writes: unknown[] = [];
  await page.route('**/api/approvals**', route => {
    if (route.request().method() === 'GET') return route.fulfill({ json: [pending] });
    writes.push(route.request().postDataJSON());
    return route.fulfill({ json: { ...pending, status: 'approved', revision: 4 } });
  });
  await page.goto('/e2e/native-approvals.html');
  await expect(page.getByRole('button', { name: 'Allow for this session', exact: true })).toBeVisible();
  await page.screenshot({ path: info.outputPath('native-approval-card.png'), fullPage: true });
  await page.getByRole('button', { name: 'Allow for this session', exact: true }).click();
  await expect(page.getByText('You allowed Refund order for this session.', { exact: true })).toBeVisible();
  expect(writes).toEqual([{ decision: 'approve_for_session', revision: 3 }]);
});

test('T05.14 EXECUTE never offers a session grant', async ({ page }) => {
  const pending = { ...approval(), tool: 'run_code', allow_for_session: false };
  await page.route('**/api/approvals**', route => route.fulfill({ json: [pending] }));
  await page.goto('/e2e/native-approvals.html');
  await expect(page.getByRole('button', { name: 'Allow once', exact: true })).toBeVisible();
  await expect(page.getByRole('button', { name: 'Allow for this session', exact: true })).toHaveCount(0);
  await expect(page.getByRole('button', { name: /Always/ })).toHaveCount(0);
});

// The platform was updated while the card waited and the host can no longer read what its run is pinned to: a true sentence, a way to ask
// again, and nothing to decide.
for (const [lang, line, again] of [
  ['en', 'The platform was updated while this card waited, so it can no longer be answered. Nothing was done. Ask again when you are ready.', 'Ask again'],
  ['fa', 'وقتی این کارت منتظر پاسخ بود، پلتفرم به‌روزرسانی شد و دیگر نمی‌توان به آن پاسخ داد. هیچ کاری انجام نشد. هر وقت آماده بودید دوباره بخواهید.', 'دوباره بخواهید'],
] as const) {
  test(`a card the platform's update ended says so and offers only to ask again (${lang})`, async ({ page }, info) => {
    await page.addInitScript(value => localStorage.setItem('agentogami_studio_language', value), lang);
    const writes: unknown[] = [];
    await page.route('**/api/approvals**', route => {
      if (route.request().method() !== 'GET') writes.push(route.request().postDataJSON());
      return route.fulfill({ json: [{ ...approval(), allow_for_session: false, ended: 'platform_updated' }] });
    });
    await page.goto('/e2e/native-approvals.html');
    const card = page.locator('.approval-card');
    await expect(card.getByRole('status')).toHaveText(line);
    await expect(card.getByRole('button')).toHaveCount(1);
    await expect(card.getByRole('timer')).toHaveCount(0);
    await page.screenshot({ path: info.outputPath(`ended-card-${lang}.png`), fullPage: true });
    await card.getByRole('button', { name: again, exact: true }).click();
    await expect(page.getByText('Asked again: 1', { exact: true })).toBeVisible();
    expect(writes).toEqual([]);
  });
}

test('a decision sent from a page older than the update ends with the same sentence, not with an error to retry', async ({ page }) => {
  const sentence = 'The platform was updated while this card waited, so it can no longer be answered. Nothing was done. Ask again when you are ready.';
  await page.route('**/api/approvals**', route => route.request().method() === 'GET' ? route.fulfill({ json: [approval()] })
    : route.fulfill({ status: 409, json: { detail: { code: 'platform_updated', message: sentence } } }));
  await page.goto('/e2e/native-approvals.html');
  await page.getByRole('button', { name: 'Allow once', exact: true }).click();
  await expect(page.getByRole('status').filter({ hasText: sentence })).toBeVisible();
  await expect(page.locator('.approval-card')).toHaveCount(0);
  await expect(page.getByText(/You allowed/)).toHaveCount(0);
});

// The owner of an agent answers the card of their own call in the try-out. Unlike a self-test, Allow really sends it, so the card says so; the
// host marks that card (`own_trial`), and no other card carries the line.
for (const [lang, line, allow] of [
  ['en', 'You are trying your own agent. If you allow this, it is really sent and can change your system.', 'Allow once'],
  ['fa', 'شما دارید دستیار خودتان را امتحان می‌کنید. اگر اجازه بدهید، این کار واقعاً فرستاده می‌شود و می‌تواند سیستم شما را تغییر دهد.', null],
] as const) {
  test(`the card of the owner's own try-out says that allowing really changes their system (${lang})`, async ({ page }, info) => {
    await page.addInitScript(value => localStorage.setItem('agentogami_studio_language', value), lang);
    let mine = true;
    await page.route('**/api/approvals**', route => route.fulfill({ json: [{ ...approval(), tool: 'create_order', allow_for_session: false, own_trial: mine,
      description: 'Create an order in Shop: POST /v1/orders, with sku = "BROWNIE-1". This changes data in your system.' }] }));
    await page.goto('/e2e/native-approvals.html');
    const card = page.locator('.approval-card');
    await expect(card.getByText(line, { exact: true })).toBeVisible();
    await expect(card).toContainText('BROWNIE-1');
    if (allow) await expect(card.getByRole('button', { name: allow, exact: true })).toBeEnabled();
    await page.screenshot({ path: info.outputPath(`own-trial-${lang}.png`), fullPage: true });
    mine = false;
    await page.reload();
    await expect(card).toBeVisible();
    await expect(card.getByText(line, { exact: true })).toHaveCount(0);
  });
}

// After the decision one short line: what was decided and the action's plain name. The values, what it does, why it waited and the request
// itself stay on the card (and in the record); repeated here they were read as a second card.
for (const [lang, buttons, lines] of [
  ['en', ['Allow once', 'Deny'], ['You allowed \u201CCreate an order in Shop\u201D once.', 'You denied \u201CCreate an order in Shop\u201D.']],
  ['ja', ['1回だけ許可', '拒否'], ['「Create an order in Shop」を1回だけ許可しました。', '「Create an order in Shop」を拒否しました。']],
] as const) {
  test(`the line after a decision is short and names the action, not the request (${lang})`, async ({ page }, info) => {
    await page.addInitScript(value => localStorage.setItem('agentogami_studio_language', value), lang);
    const said = 'Create an order in Shop, with post id = 3; sku = "BROWNIE-1, with a = 1". This changes data in your system. This action normally goes through at once. '
      + 'It waits for a person when the agent is being tried out, when a schedule or a webhook started the run, or when a limit for one hour is reached.';
    const pending = { ...approval(), tool: 'create_order', allow_for_session: false, own_trial: true, description: `${said} Request: POST /v1/orders.` };
    let status = 'approved';
    await page.route('**/api/approvals**', route => route.fulfill({ json: route.request().method() === 'GET' ? [pending]
      : { ...pending, status, revision: 4 } }));
    for (const [index, button] of buttons.entries()) {
      status = index ? 'denied' : 'approved';
      await page.goto('/e2e/native-approvals.html');
      const card = page.locator('.approval-card');
      await expect(card.getByText(said, { exact: true })).toBeVisible();
      const request = card.getByText('POST /v1/orders', { exact: true });
      await expect(request).toBeHidden();                 // in the card's details, for who wants it
      await card.locator('summary').click();
      await expect(request).toBeVisible();
      if (!index) await card.screenshot({ path: info.outputPath(`through-try-out-${lang}.png`) });
      await page.getByRole('button', { name: button, exact: true }).click();
      await expect(page.getByRole('status')).toHaveText(lines[index]);
      await page.screenshot({ path: info.outputPath(`after-${index ? 'deny' : 'allow'}-${lang}.png`), fullPage: true });
    }
  });
}

test('a card written before with the request inside its sentence, and one with no short name, still get a short line', async ({ page }, info) => {
  const pending = { ...approval(), tool: 'delete_sample_task', allow_for_session: false, description: '' };
  await page.route('**/api/approvals**', route => route.fulfill({ json: route.request().method() === 'GET' ? [pending]
    : { ...pending, status: 'denied', revision: 4 } }));
  for (const [description, line] of [
    ['Simulate deleting a task in Tasks: DELETE /todos/12, with task_id = 12. This changes data in your system.', 'You denied \u201CSimulate deleting a task in Tasks\u201D.'],
    ['Retire the test question "Delete task 12." (now approved, then retired). We wrote it from your words: "Ask me each time.". Go live will no longer wait for this request.',
      'You denied \u201CRetire the test question "Delete task 12."\u201D.'],
    ['Take the test question "Hello there. Delete task 12." out of the self-test. We wrote it from your words: "Ask me each time.".',
      'You denied \u201CTake the test question "Hello there. Delete task 12." out of the self-test\u201D.'],
    [`${'A very long description of what this does '.repeat(8)}in Tasks, with id = 1. This changes data in your system.`, 'You denied \u201Cdelete sample task\u201D.']]) {
    pending.description = description;
    await page.goto('/e2e/native-approvals.html');
    await expect(page.getByRole('button', { name: 'Deny', exact: true })).toBeVisible();
    if (description.startsWith('Take')) await page.screenshot({ path: info.outputPath('test-question-card.png'), fullPage: true });
    await page.getByRole('button', { name: 'Deny', exact: true }).click();
    await expect(page.getByRole('status')).toHaveText(line);
  }
});

test('T05.14c Esc closes an approval card and leaves it pending', async ({ page }) => {
  const pending = approval();
  const writes: string[] = [];
  await page.route('**/api/approvals**', route => {
    if (route.request().method() !== 'GET') writes.push(route.request().postData() || '');
    return route.fulfill({ json: [pending] });
  });
  await page.goto('/e2e/native-approvals.html');
  const allow = page.getByRole('button', { name: 'Allow once', exact: true });
  await allow.focus();
  await allow.press('Escape');
  await expect(page.getByRole('button', { name: 'Review requested action' })).toBeFocused();
  await expect(allow).toHaveCount(0);
  expect(writes).toEqual([]);
  await page.getByRole('button', { name: 'Review requested action' }).click();
  await expect(allow).toBeEnabled();
  await expect(page.getByText(/You allowed|You denied/)).toHaveCount(0);
});

test('T05.14b a stale approval shows a conflict and changes nothing', async ({ page }) => {
  const pending = approval();
  const writes: unknown[] = [];
  await page.route('**/api/approvals**', route => {
    if (route.request().method() === 'GET') return route.fulfill({ json: [pending] });
    writes.push(route.request().postDataJSON());
    return route.fulfill({ status: 409, json: { detail: 'server-private-conflict-detail' } });
  });
  await page.goto('/e2e/native-approvals.html');
  const allow = page.getByRole('button', { name: 'Allow once', exact: true });
  await allow.click();
  await expect(page.getByRole('alert')).toContainText('This approval changed.');
  await expect(allow).toBeDisabled();
  await expect(page.getByText('Refreshes: 1', { exact: true })).toBeVisible();
  await expect(page.getByRole('button', { name: 'Refresh approval' })).toBeVisible();
  await expect(page.getByText(/You allowed|server-private-conflict-detail/)).toHaveCount(0);
  expect(writes).toEqual([{ decision: 'approve', revision: 3 }]);
});

test('T05.14 expiry counts down, refreshes and blocks every stale action without posting', async ({ page }) => {
  await page.clock.install({ time: new Date('2030-01-01T00:00:00Z') });
  const pending = { ...approval(), expires_at: '2030-01-01T00:00:02Z' };
  const writes: string[] = [];
  await page.route('**/api/approvals**', route => {
    if (route.request().method() !== 'GET') writes.push(route.request().postData() || '');
    return route.fulfill({ json: [pending] });
  });
  await page.goto('/e2e/native-approvals.html');
  await expect(page.getByRole('timer')).toContainText('Expires in');
  await page.clock.fastForward(3000);
  await expect(page.getByRole('timer')).toHaveText('Expired');
  await expect(page.getByRole('button', { name: 'Allow once', exact: true })).toBeDisabled();
  await expect(page.getByRole('button', { name: 'Allow for this session', exact: true })).toBeDisabled();
  await expect(page.getByText('Refreshes: 1', { exact: true })).toBeVisible();
  expect(writes).toEqual([]);
});

for (const decision of ['deny', 'request_changes'] as const) {
  test(`T05.14 ${decision} uses native status and optional note without editing arguments`, async ({ page }) => {
    const pending = approval();
    const writes: unknown[] = [];
    let release!: () => void;
    const gate = new Promise<void>(resolve => { release = resolve; });
    await page.route('**/api/approvals**', async route => {
      if (route.request().method() === 'GET') return route.fulfill({ json: [pending] });
      writes.push(route.request().postDataJSON());
      await gate;
      return route.fulfill({ json: { ...pending, status: decision === 'deny' ? 'denied' : 'superseded', revision: 4 } });
    });
    await page.goto('/e2e/native-approvals.html');
    const note = 'Use the original amount.';
    await page.getByRole('button', { name: decision === 'deny' ? 'Deny' : 'Request changes', exact: true }).click();
    if (decision === 'request_changes') {
      await page.getByRole('textbox', { name: 'Requested changes' }).fill(note);
      await page.getByRole('button', { name: 'Send change request' }).click();
    }
    await expect.poll(() => writes.length).toBe(1);
    await expect(page.getByRole('textbox', { name: 'Message your agent' })).toHaveValue('');
    release();
    await expect(page.getByText(decision === 'deny' ? 'You denied Refund order.' : 'You requested changes to Refund order.', { exact: true })).toBeVisible();
    expect(writes).toEqual([{ decision, revision: 3, ...(decision === 'request_changes' ? { note } : {}) }]);
    // what they wrote stands under the line, so the conversation shows their own words and not only that they wrote some
    await expect(page.getByRole('status').getByText(note, { exact: true })).toHaveCount(decision === 'request_changes' ? 1 : 0);
    // the note went with the decision: the page is told that changes were requested, and no copy of it waits in the message box
    await expect(page.getByText('Changes requested', { exact: true })).toHaveCount(decision === 'request_changes' ? 1 : 0);
    await expect(page.getByRole('textbox', { name: 'Message your agent' })).toHaveValue('');
  });
}

// Walk of 2026-12-23: the box was the browser's own small one beside its label.
test('the box for the requested changes is as wide as the card, under its label, with room for a few lines', async ({ page }) => {
  await page.route('**/api/approvals**', route => route.fulfill({ json: [approval()] }));
  await page.goto('/e2e/native-approvals.html');
  await page.getByRole('button', { name: 'Request changes', exact: true }).click();
  const box = (await page.getByRole('textbox', { name: 'Requested changes' }).boundingBox())!;
  const label = (await page.getByText('Requested changes', { exact: true }).boundingBox())!;
  const card = (await page.getByLabel('Approval request').boundingBox())!;
  expect(box.width).toBeGreaterThan(card.width * .85);
  expect(box.height).toBeGreaterThanOrEqual(80);
  expect(box.y).toBeGreaterThanOrEqual(label.y + label.height);
});

test('T05.14 run-scoped pending cards follow the bounded native pages', async ({ page }) => {
  const pending = approval();
  const offsets: string[] = [];
  await page.route('**/api/approvals**', route => {
    const query = new URL(route.request().url()).searchParams;
    offsets.push(query.get('offset') || '');
    expect(query.get('limit')).toBe('100');
    expect(query.get('status')).toBe('pending');
    return route.fulfill({ json: query.get('offset') === '0' ? Array.from({ length: 100 }, (_, index) => ({
      ...pending, approval_id: `other-${index}`, run_id: 'other-run', description: 'Unrelated action',
    })) : [pending] });
  });
  await page.goto('/e2e/native-approvals.html');
  await expect(page.getByRole('heading', { name: 'Refund order' })).toBeVisible();
  await expect(page.getByText('Unrelated action', { exact: true })).toHaveCount(0);
  expect(offsets).toEqual(['0', '100']);
});

test('T05.14 an incomplete acknowledgment never becomes a committed decision line', async ({ page }) => {
  const pending = approval();
  await page.route('**/api/approvals**', route => {
    if (route.request().method() === 'GET') return route.fulfill({ json: [pending] });
    return route.fulfill({ json: { ...pending, revision: undefined, status: 'approved' } });
  });
  await page.goto('/e2e/native-approvals.html');
  await page.getByRole('button', { name: 'Allow once', exact: true }).click();
  await expect(page.getByRole('alert')).toContainText('Could not confirm this decision.');
  await expect(page.getByText('You allowed Refund order once.', { exact: true })).toHaveCount(0);
});

test(' an email card shows the exact recipient, subject and message, its lines kept', async ({ page }) => {
  const body = 'Hello Ana,\nyour cake is ready for pickup at 4.\n\nThe bakery';
  const pending = { ...approval(), tool: 'send_email', allow_for_session: false, resource_key: 'email:recipient:ana@client.example',
    description: `Send an email to ana@client.example from your mail account.\nSubject: Your order\n\n${body}\n\nOnce sent, an email cannot be taken back.`,
    args: { to: 'ana@client.example', subject: 'Your order', body } };
  const writes: unknown[] = [];
  await page.route('**/api/approvals**', route => {
    if (route.request().method() === 'GET') return route.fulfill({ json: [pending] });
    writes.push(route.request().postDataJSON());
    return route.fulfill({ json: { ...pending, status: 'approved', revision: 4 } });
  });
  await page.goto('/e2e/native-approvals.html');
  await expect(page.getByRole('heading', { name: 'Send this email?' })).toBeVisible();
  const email = page.getByRole('definition');
  await expect(email.nth(0)).toHaveText('ana@client.example');
  await expect(email.nth(1)).toHaveText('Your order');
  expect(await email.nth(2).innerText()).toBe(body);
  await expect(page.getByRole('button', { name: 'Allow for this session', exact: true })).toHaveCount(0);
  await page.getByRole('button', { name: 'Allow once', exact: true }).click();
  await expect(page.getByText('You allowed this email once.', { exact: true })).toBeVisible();
  expect(writes).toEqual([{ decision: 'approve', revision: 3 }]);
});

// Seal (origami motion): a small envelope beside the title; its flap folds shut and a seal lands, once for each approval id.
const sealMotion = (page: Page) => page.evaluate(() => {
  const part = (name: string) => document.querySelector(`.approval-seal-${name}`);
  const motion = (node: Element | null) => node ? getComputedStyle(node).animationName : 'missing';
  return { envelope: document.querySelectorAll('.approval-seal').length, flap: motion(part('flap')), seal: motion(part('diamond')),
    running: document.getAnimations().map(each => (each as CSSAnimation).animationName).sort() };
});

test('Seal: the envelope sits beside the title, plays once for an approval id, and not again for the same id', async ({ page }) => {
  const pending = approval();
  await page.route('**/api/approvals**', route => route.fulfill({ json: [pending] }));
  await page.goto('/e2e/native-approvals.html');
  await expect(page.getByRole('heading', { name: 'Refund order' })).toBeVisible();
  // the first view of this approval: the flap folds and the seal lands
  expect(await sealMotion(page)).toEqual({ envelope: 1, flap: 'approval-seal-flap', seal: 'approval-seal-land',
    running: ['approval-seal-flap', 'approval-seal-land'] });
  // the envelope is decoration: not read out, not a tab stop, and the buttons and the title are where they were
  const card = page.getByRole('region', { name: 'Approval' });
  await expect(card.locator('.approval-seal')).toHaveAttribute('aria-hidden', 'true');
  await expect(page.getByRole('button', { name: 'Allow once', exact: true })).toBeEnabled();
  // the title and the envelope do not overlap
  const [title, seal] = await Promise.all([card.getByRole('heading').evaluate(node => {
    const range = document.createRange(); range.selectNodeContents(node); return range.getBoundingClientRect().toJSON(); }),
    card.locator('.approval-seal').boundingBox()]);
  expect(seal && (title.right <= seal.x + 0.5 || title.left >= seal.x + seal.width - 0.5), 'the title text does not run under the envelope').toBe(true);
  // the card closed and opened again (a new element for the same approval): the envelope is there, sealed, and does not move
  const allow = page.getByRole('button', { name: 'Allow once', exact: true });
  await allow.focus();
  await allow.press('Escape');
  await page.getByRole('button', { name: 'Review requested action' }).click();
  expect(await sealMotion(page)).toEqual({ envelope: 1, flap: 'none', seal: 'none', running: [] });
  // a reload of the same approval in the same visit: still no replay
  await page.reload();
  await expect(page.getByRole('heading', { name: 'Refund order' })).toBeVisible();
  expect(await sealMotion(page)).toEqual({ envelope: 1, flap: 'none', seal: 'none', running: [] });
  // another approval is a new envelope to seal
  const second = { ...pending, approval_id: 'approval-second-id' };
  await page.unroute('**/api/approvals**');
  await page.route('**/api/approvals**', route => route.fulfill({ json: [second] }));
  await page.goto('/e2e/native-approvals.html?approval=approval-second-id');
  await expect(page.getByRole('heading', { name: 'Refund order' })).toBeVisible();
  expect(await sealMotion(page)).toEqual({ envelope: 1, flap: 'approval-seal-flap', seal: 'approval-seal-land',
    running: ['approval-seal-flap', 'approval-seal-land'] });
  // SHOTS_DIR: the owner's look at the card, folding (paused part way), then sealed, in both themes at 1440 and 390 px wide
  const shots = process.env.SHOTS_DIR;
  if (shots) {
    const card = page.getByRole('region', { name: 'Approval' });
    for (const [at, name] of [[140, 'folding'], [330, 'landing']] as const) {
      await page.evaluate(time => document.getAnimations().forEach(each => { each.pause(); each.currentTime = time; }), at);
      await card.screenshot({ path: `${shots}/approval-seal-${name}.png` });
    }
    await page.evaluate(() => document.getAnimations().forEach(each => each.finish()));
    for (const width of [1440, 390]) for (const theme of ['light', 'dark'] as const) {
      await page.setViewportSize({ width, height: 700 });
      await page.evaluate(mode => { document.documentElement.dataset.theme = mode; }, theme);   // the fixture has no theme script
      await page.waitForTimeout(500);   // colours settle after the switch
      await page.screenshot({ path: `${shots}/approval-card-${width}-${theme}.png` });
      expect(await page.evaluate(() => document.documentElement.scrollWidth <= document.documentElement.clientWidth), 'no sideways scroll').toBe(true);
    }
  }
});

test('Seal: under reduced motion nothing moves and the envelope is shown closed', async ({ page }) => {
  await page.emulateMedia({ reducedMotion: 'reduce' });
  const pending = approval();
  await page.route('**/api/approvals**', route => route.fulfill({ json: [pending] }));
  await page.goto('/e2e/native-approvals.html');
  await expect(page.getByRole('heading', { name: 'Refund order' })).toBeVisible();
  expect(await sealMotion(page)).toEqual({ envelope: 1, flap: 'none', seal: 'none', running: [] });
  // the end state: the flap is not turned over and the seal diamond is drawn
  const state = await page.evaluate(() => {
    const flap = getComputedStyle(document.querySelector('.approval-seal-flap')!), seal = getComputedStyle(document.querySelector('.approval-seal-diamond')!);
    return { flap: flap.transform, flapFill: flap.fill, sealOpacity: seal.opacity, sealTransform: seal.transform };
  });
  expect(state.flap).toBe('none');
  expect(state.sealOpacity).toBe('1');
  expect(state.sealTransform).toBe('none');
  expect(state.flapFill).not.toBe('none');
});
