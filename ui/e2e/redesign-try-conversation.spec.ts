import { expect, test, type Page } from '@playwright/test';
import { HASH, journeyHost, moveTo, runResult, WS, type JourneyState } from './journey-fixtures';

/** The try-out sends what the owner sees. The "Try it here" panel looked empty and silently went on with an old conversation: after a new
 * version the agent repeated the old one's refusals. A message goes to a new conversation unless the panel shows the one it continues. */
const TRY = `/workspaces/${WS}/agent/try`;
const NEW_CHAT = 'Your next message starts a new chat. The agent does not know the messages above.';
const NAME = /^[0-9a-f]{32}$/;
const box = (page: Page) => page.getByRole('textbox', { name: 'Message your agent', exact: true });
const own = (page: Page) => page.getByRole('region', { name: 'Your message', exact: true });

/** The host's try-out: each message is a run of its own, answered with its number, and the workspace's test chats can be read. */
async function host(page: Page) {
  const reads = { hold: Promise.resolve() };   // a test may keep the conversation's read waiting
  const state = await journeyHost(page, 'try');
  const started: Record<string, unknown>[] = [];
  const earlier = [{ run_id: 'old-1', question: 'Our list for tonight?', answer: 'Only staff may see that.' }];   // the workspace's first chat
  const chats = () => {
    const found = new Map<string, { run_id: string; question: string; answer: string }[]>([[`agent:${WS}`, [...earlier]]]);
    started.forEach((body, at) => {
      const session = body.conversation ? `agent:${WS}:${body.conversation}` : `agent:${WS}`;
      found.set(session, [...found.get(session) ?? [], { run_id: `try-${at + 1}`, question: String(body.input), answer: `Answer ${at + 1}` }]);
    });
    return found;
  };
  await page.route(url => url.pathname === `/api/workspaces/${WS}/agent/runs`, route => {
    started.push(route.request().postDataJSON() as Record<string, unknown>);
    return route.fulfill({ status: 202, json: { run_id: `try-${started.length}` } });
  });
  await page.route(url => /\/agent\/runs\/[^/]+$/.test(url.pathname), route => {
    const run = new URL(route.request().url()).pathname.split('/').at(-1)!;
    return route.fulfill({ json: runResult({ run_id: run, status: 'completed', output: `Answer ${run.split('-')[1]}` }) });
  });
  await page.route(url => url.pathname.startsWith(`/api/workspaces/${WS}/conversations/test/`), async route => {
    await reads.hold;
    const session = decodeURIComponent(new URL(route.request().url()).pathname.split('/').at(-1)!);
    const turns = chats().get(session);
    return turns === undefined ? route.fulfill({ status: 404, json: { detail: 'no conversation' } }) : route.fulfill({ json: { source: 'test',
      state: { state: 'ok' }, conversation: { session_id: session, source: 'test', truncated: false, total_turns: turns.length,
        turns: turns.map(turn => ({ ...turn, at: '2026-12-20T10:00:00Z', state: 'done', sources: [], ratings: [] })) } } });
  });
  return { state, started, reads };
}

async function say(page: Page, words: string, answer: string) {
  await box(page).fill(words);
  await box(page).press('Enter');
  await expect(page.getByText(answer, { exact: true })).toBeVisible();
}

/** The Brain built another version, and the page has read it. */
async function newVersion(page: Page, state: JourneyState) {
  moveTo(state, 'new-version');
  expect((state.review.spec as { spec_hash: string }).spec_hash).not.toBe(HASH);
}

test('a panel that shows no earlier turn sends to a conversation of its own, whatever this browser or the workspace had before', async ({ page }) => {
  const { started } = await host(page);
  await page.goto(TRY);
  await expect(page.getByLabel('Starter questions')).toBeVisible();
  await say(page, 'Our list for tonight?', 'Answer 1');
  await say(page, 'And tomorrow?', 'Answer 2');
  expect(started[0].conversation, 'not the first chat of the workspace, whose turns the panel does not show').toMatch(NAME);
  expect(started[1].conversation, 'the panel shows the first turn, so the second goes on with it').toBe(started[0].conversation);
  await page.goto(TRY);   // opened again, empty
  await expect(page.getByLabel('Starter questions')).toBeVisible();
  await say(page, 'Hello?', 'Answer 3');
  expect(started[2].conversation).toMatch(NAME);
  expect(started[2].conversation, 'an empty panel is a new conversation').not.toBe(started[0].conversation);
});

test('after a reload the panel shows the turns of the conversation it goes on with', async ({ page }) => {
  const { started } = await host(page);
  await page.goto(TRY);
  await say(page, 'First question', 'Answer 1');
  await say(page, 'Second question', 'Answer 2');
  await page.reload();
  await expect(own(page)).toHaveCount(2);
  await expect(page.getByText('First question', { exact: true })).toBeVisible();
  await expect(page.getByText('Answer 1', { exact: true })).toBeVisible();
  await expect(page.getByText(NEW_CHAT, { exact: true })).toHaveCount(0);
  await say(page, 'Third question', 'Answer 3');
  expect(started[2].conversation).toBe(started[0].conversation);
  await expect(own(page)).toHaveCount(3);
});

test('a message written before the opened conversation is read waits for it, and goes on in it', async ({ page }) => {
  const { started, reads } = await host(page);
  await page.goto(TRY);
  await say(page, 'First question', 'Answer 1');
  let read!: () => void;
  reads.hold = new Promise<void>(resolve => { read = resolve; });
  await page.reload();
  await expect(page.getByText('Answer 1', { exact: true })).toBeVisible();
  await box(page).fill('Second question');
  await expect(page.getByRole('button', { name: 'Send', exact: true })).toBeDisabled();
  await box(page).press('Enter');
  await expect(box(page)).toHaveValue('Second question');
  read();
  await expect(page.getByRole('button', { name: 'Send', exact: true })).toBeEnabled();
  await box(page).press('Enter');
  await expect(page.getByText('Answer 2', { exact: true })).toBeVisible();
  expect(started).toHaveLength(2);
  expect(started[1].conversation).toBe(started[0].conversation);
});

test('after a new version the first message goes out in a new conversation: the panel says so before, and shows only it after', async ({ page }) => {
  const { state, started } = await host(page);
  await page.goto(TRY);
  await say(page, 'Our list for tonight?', 'Answer 1');
  await newVersion(page, state);
  await page.reload();
  await expect(page.getByText(NEW_CHAT, { exact: true })).toBeVisible();
  await expect(page.getByText('Answer 1', { exact: true })).toBeVisible();   // what they were reading stays until they write
  await say(page, 'Our list for tonight, please', 'Answer 2');
  expect(started[1].conversation).toMatch(NAME);
  expect(started[1].conversation).not.toBe(started[0].conversation);
  await expect(own(page)).toHaveCount(1);
  await expect(page.getByText('Answer 1', { exact: true })).toHaveCount(0);
  await expect(page.getByText(NEW_CHAT, { exact: true })).toHaveCount(0);
  await say(page, 'And tomorrow?', 'Answer 3');
  expect(started[2].conversation, 'the new conversation goes on').toBe(started[1].conversation);
});

test('a version built while the panel is open starts a new conversation too', async ({ page }) => {
  const { state, started } = await host(page);
  await page.goto(`/workspaces/${WS}/agent/design`);
  await page.getByRole('region', { name: 'Try it' }).getByRole('button', { name: 'Try it here' }).click();
  await say(page, 'Our list for tonight?', 'Answer 1');
  await newVersion(page, state);
  await expect(page.getByText(NEW_CHAT, { exact: true })).toBeVisible({ timeout: 20_000 });   // the page reads the review by itself
  await say(page, 'Our list for tonight, please', 'Answer 2');
  expect(started[1].conversation).toMatch(NAME);
  expect(started[1].conversation).not.toBe(started[0].conversation);
});

test('Reset chat starts an empty conversation', async ({ page }) => {
  const { started } = await host(page);
  await page.goto(TRY);
  await say(page, 'First question', 'Answer 1');
  await page.getByRole('button', { name: 'Reset chat', exact: true }).click();
  await expect(own(page)).toHaveCount(0);
  await say(page, 'Second question', 'Answer 2');
  expect(started[1].conversation).toMatch(NAME);
  expect(started[1].conversation).not.toBe(started[0].conversation);
  await expect(own(page)).toHaveCount(1);
});
