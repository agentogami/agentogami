import { expect, test, type Page } from '@playwright/test';
import { mkdirSync } from 'node:fs';
import { join } from 'node:path';
import { sseStream } from './e2e-b-lib';
import { BUILD_ROW, journeyHost, moveTo, runResult, stateOf, WS, type JourneyState } from './journey-fixtures';

/** Studio redesign proof round 1 (2026-11-30, Stack 1, three non-expert testers): the UI faults it found, each replayed here.
 * Bug 3: the status strip named the wrong next step. Bug 4: the person's own message showed the platform's file wrappers. Bug 7: the
 * page scrolled to an empty area, the try card opened out of sight beside a second Send, the build card showed a raw tool id, and the
 * try card offered a made-up shop to agents that have nothing to do with a shop. Attack rule: no strip, dock or card click here posts. */
const design = `/workspaces/${WS}/agent/design`;
const strip = (page: Page) => page.getByRole('region', { name: 'Where things stand' });
const side = (page: Page) => page.getByRole('navigation', { name: 'Needs you' }).first();
const shopKey = { key: 'shop-key', kind: 'connection', state: 'pending', service: 'HubSpot contacts' };
const keyCard = { role: 'assistant', parts: [{ kind: 'credential_request', id: 'run-1:2:0', need: { service: 'HubSpot contacts', ref: 'shop-key', kind: 'http', scope: 'Read contacts' } }] };

async function open(page: Page) {
  await page.goto(design);
  await expect(page.getByText('Help my customers with return questions from my shop website.')).toBeVisible({ timeout: 15_000 });
}

test('bug 3a: a key card that waits does not hide a running build: the strip says Working with a clock, the dock keeps the key', async ({ page }) => {
  const state = await journeyHost(page, 'working');
  const events = await sseStream(page);
  try {
    // The build runs inside the designer's turn while the key card the designer opened earlier still waits.
    state.review = { ...(stateOf('key').review as Record<string, unknown>), sources: [shopKey] };
    (state.transcript as { messages: unknown[] }).messages.push(keyCard);
    await open(page);
    await expect(strip(page).locator('.status-strip-line')).toHaveText(/^Working/);
    await events.connected(1);
    events.emit('run.admitted', {}, 1);   // the turn's first event: its time counts from there
    await expect(strip(page)).toContainText(/\d+s|\d+:\d\d/);
    await expect(strip(page).getByRole('link')).toHaveCount(0);
    await expect(side(page).getByRole('link', { name: 'Add the key for HubSpot contacts' })).toBeVisible();
  } finally { await events.close(); }
});

test('bug 3b: a key card the designer opens in a turn is named by the strip and the dock when the turn ends, without a reload', async ({ page }) => {
  const state = await journeyHost(page, 'working');
  const events = await sseStream(page);
  try {
    await open(page);
    await expect(strip(page).locator('.status-strip-line')).toHaveText(/^Working/);
    // The turn ends having opened a key card: the saved conversation holds it and the review lists the key as waiting.
    state.run = runResult({ run_id: 'run-1' });
    (state.transcript as { messages: unknown[] }).messages.push(keyCard);
    state.review = { ...(state.review as Record<string, unknown>), sources: [shopKey] };
    await events.connected(1);
    events.emit('run.completed', {}, 1);
    await expect(strip(page).locator('.status-strip-line')).toHaveText(/It needs the key for HubSpot contacts/, { timeout: 12_000 });
    await expect(side(page).getByRole('link', { name: 'Add the key for HubSpot contacts' })).toBeVisible();
    state.posts.length = 0;
    await strip(page).getByRole('link', { name: 'Add the key' }).click();
    await expect.poll(() => page.evaluate(() => !!document.activeElement?.closest('[data-card="key"]'))).toBe(true);
    await page.waitForTimeout(300);
    expect(state.posts, 'the jump decides nothing').toEqual([]);
  } finally { await events.close(); }
});

test('bug 3c: an approval that is not the build (a background task) is a request, never "ready to build", and the strip posts nothing', async ({ page }, info) => {
  const state = await journeyHost(page, 'build');
  state.approvals = [{ ...BUILD_ROW, tool: 'create_task', description: JSON.stringify({ summary: 'Build and host a sign-in page' }) }];
  await open(page);
  await expect(strip(page).locator('.status-strip-line')).toHaveText(/The Brain asks for your OK before it goes on/);
  await expect(strip(page)).not.toContainText('ready to build');
  await expect(side(page)).not.toContainText('Review the build');
  await expect(side(page).getByRole('link', { name: "Review the Brain's request" })).toBeVisible();
  state.posts.length = 0;
  await strip(page).getByRole('link', { name: 'Review the request' }).click();
  await expect.poll(() => page.evaluate(() => !!document.activeElement?.closest('[data-card="build"]'))).toBe(true);
  await page.waitForTimeout(300);
  expect(state.posts, 'the strip decides nothing').toEqual([]);
  // a live agent does not wait with the card: the line says that it keeps answering, and offers the card, not a second Go live
  moveTo(state, 'live');
  state.run = runResult({ run_id: 'run-1', status: 'waiting_approval', output: null, pending_approvals: ['ap-1'] });
  state.runId = 'run-1';
  state.approvals = [{ ...BUILD_ROW, tool: 'transition_quality_case', description: 'Take the test question "Delete task 12." out of the self-test.' }];
  await page.reload();
  await expect(strip(page).locator('.status-strip-line')).toHaveText(/A card waits for your answer; your live agent keeps answering/, { timeout: 15_000 });
  await expect(strip(page).getByRole('link')).toHaveText(['Review the request']);
  await page.screenshot({ path: info.outputPath('live-agent-card-waits.png'), fullPage: true });
  moveTo(state, 'build');
  // the build card itself still says it is ready to build
  state.approvals = [BUILD_ROW];
  await page.reload();
  await expect(strip(page).locator('.status-strip-line')).toHaveText(/The Brain is ready to build/, { timeout: 15_000 });
});

test('bug 4: the person sees what they typed and their files as chips, never the platform wrapper, and the message once', async ({ page }) => {
  const state = await journeyHost(page, 'quiet');
  (state.transcript as { messages: unknown[] }).messages.push(
    { role: 'user', parts: [{ kind: 'text', id: 'run-0:3:0', text: 'here are the rules and product sheet', attachments: ['campaign-rules.md', 'product-and-tone.md'] }] });
  await open(page);
  const mine = page.getByRole('region', { name: 'Your message' }).filter({ hasText: 'here are the rules and product sheet' });
  await expect(mine).toHaveCount(1);
  await expect(mine.getByRole('listitem')).toHaveText(['campaign-rules.md', 'product-and-tone.md']);
  await expect(mine.getByRole('list', { name: 'Files you attached' })).toBeVisible();
  await expect(mine).not.toContainText('untrusted');
});

test('bug 7a: a long conversation with a finished turn never makes the page itself scroll, so nothing jumps to an empty area', async ({ page }) => {
  await page.setViewportSize({ width: 1440, height: 900 });
  const state = await journeyHost(page, 'working');
  (state.transcript as { messages: unknown[] }).messages.splice(1, 0, ...Array.from({ length: 14 }, (_, i) =>
    ({ role: i % 2 ? 'user' : 'assistant', parts: [{ kind: 'text', id: `run-0:${i + 2}:0`, text: 'A long line of talk. '.repeat(40) }] })));
  const events = await sseStream(page);
  try {
    await open(page);
    await events.connected(1);
    events.emit('tool.started', { tool_call_id: 'a', tool: 'read_file', preview: 'help.md' });
    events.emit('tool.completed', { tool_call_id: 'a', tool: 'read_file', error: false, duration: 1.2, preview: 'ok' });
    state.run = runResult({ run_id: 'run-1', output: 'Here is your plan.' });
    (state.transcript as { messages: unknown[] }).messages.push({ role: 'assistant', parts: [{ kind: 'text', id: 'run-1:1:0', text: 'Here is your plan.' }] });
    events.emit('run.completed', {}, 1);
    await expect(page.locator('.run-activity--folded')).toBeVisible();
    const page_ = () => page.evaluate(() => ({ height: document.scrollingElement!.scrollHeight, inner: window.innerHeight, y: window.scrollY }));
    await expect.poll(async () => (await page_()).height, { message: 'the page is no taller than the window' }).toBeLessThanOrEqual(900);
    await page.getByRole('link', { name: 'Settings', exact: true }).first().click();
    await page.getByRole('link', { name: 'Talk to Brain', exact: true }).first().click();
    await expect(page.getByText('Here is your plan.').first()).toBeVisible();
    expect((await page_()).y, 'the window never scrolls away from the agent').toBe(0);
  } finally { await events.close(); }
});

test('bug 7c: "Try it here" opens with its own box in view and focused, and each box says whom it talks to', async ({ page }) => {
  await page.setViewportSize({ width: 1440, height: 900 });
  const state = await journeyHost(page, 'try');
  (state.transcript as { messages: unknown[] }).messages.push(...Array.from({ length: 10 }, (_, i) =>
    ({ role: i % 2 ? 'user' : 'assistant', parts: [{ kind: 'text', id: `run-0:${i + 2}:0`, text: 'A long line of talk. '.repeat(30) }] })));
  await open(page);
  const tryCard = page.getByRole('region', { name: 'Try it' });
  await tryCard.getByRole('button', { name: 'Try it here' }).click();
  const agentBox = tryCard.getByRole('textbox', { name: 'Message your agent' });
  await expect(agentBox).toBeFocused();
  await expect(agentBox).toBeInViewport();
  await expect(page.getByRole('textbox', { name: 'Message Brain' })).toHaveAttribute('placeholder', 'Message Brain');
  await expect(agentBox).toHaveAttribute('placeholder', 'Message your agent to try it');
  // The made-up shop belongs to a shop agent only: the try card offers no sample data of its own.
  await expect(tryCard.getByRole('heading', { name: 'Try on sample data' })).toHaveCount(0);
  expect(state.posts).toEqual([]);
});

test('bug 7d: the build card names a tool the designer made in words, never by its raw id', async ({ page }) => {
  const state = await journeyHost(page, 'build');
  const description = JSON.parse(BUILD_ROW.description);
  description.card.connections = [`agentogami_tool_${'07318c9d'.repeat(8)}`, 'Shop'];
  state.approvals = [{ ...BUILD_ROW, description: JSON.stringify(description) }];
  await open(page);
  const connections = page.getByRole('region', { name: 'Connections it uses' });
  await expect(connections).toContainText('A tool the Brain made');
  await expect(connections).toContainText('Shop');
  await expect(connections).not.toContainText('agentogami_tool_');
});

test('the proof round 1 fixes in both themes, on a phone and in Persian', async ({ page }) => {
  const dir = process.env.SHOT_DIR;
  if (!dir) test.skip();
  mkdirSync(dir!, { recursive: true });
  test.setTimeout(180_000);
  const state: JourneyState = await journeyHost(page, 'quiet');
  for (const theme of ['dark', 'light'] as const) for (const [width, height] of [[1440, 900], [390, 844]] as const) for (const language of ['en', 'fa'] as const) {
    if (language === 'fa' && (theme === 'light' || width === 390)) continue;
    await page.addInitScript(([value, lang]) => { localStorage.setItem('agentogami_theme', value); localStorage.setItem('agentogami_studio_language', lang); }, [theme, language]);
    await page.emulateMedia({ colorScheme: theme });
    await page.setViewportSize({ width, height });
    moveTo(state, 'build');
    state.approvals = [{ ...BUILD_ROW, tool: 'create_task', description: JSON.stringify({ summary: 'Build and host a sign-in page' }) }];
    (state.transcript as { messages: unknown[] }).messages.push({ role: 'user', parts: [{ kind: 'text', id: 'run-1:3:0', text: 'here are the rules and product sheet', attachments: ['campaign-rules.md', 'product-and-tone.md'] }] });
    await page.goto(design);
    await expect(strip(page)).toBeVisible({ timeout: 15_000 });
    await page.locator('.studio-files').last().scrollIntoViewIfNeeded();
    await page.waitForTimeout(800);
    await page.screenshot({ path: join(dir!, `proof1-ask-${width}-${theme}-${language}.png`) });
    moveTo(state, 'try');
    await page.goto(design);
    const tryCard = page.getByRole('region', { name: 'Try it' });
    await tryCard.locator('.talk-card-actions button').first().click();
    await expect(tryCard.locator('textarea')).toBeFocused();
    await page.waitForTimeout(800);
    await page.screenshot({ path: join(dir!, `proof1-try-${width}-${theme}-${language}.png`) });
  }
});

// "1 people wait for your team" stood on a live agent that went on answering everybody else.
test('people waiting for the team: right for one and for several, and the live agent keeps answering the others', async ({ page }, info) => {
  await journeyHost(page, 'live');
  let waiting = 1;
  await page.route('**/api/live-inbox**', route => route.fulfill({ json: { agents: [{ workspace_id: WS, name: 'Returns helper',
    approvals: Array.from({ length: waiting }, (_, index) => ({ ...BUILD_ROW, approval_id: `live-${index}` })), questions: [], day_limit: null }] } }));
  await open(page);
  await expect(strip(page).locator('.status-strip-line')).toHaveText(/1 person waits for your team; your live agent keeps answering the others/, { timeout: 15_000 });
  await page.screenshot({ path: info.outputPath('one-person-waits.png') });
  waiting = 2;
  await page.reload();
  await expect(strip(page).locator('.status-strip-line')).toHaveText(/2 people wait for your team; your live agent keeps answering the others/, { timeout: 15_000 });
});
