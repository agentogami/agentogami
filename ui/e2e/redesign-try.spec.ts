import { expect, test, type Page } from '@playwright/test';
import { mkdirSync } from 'node:fs';
import { join } from 'node:path';
import { journeyHost, moveTo, WS, type JourneyState, type Step } from './journey-fixtures';

/** Studio redesign slice 4: the inline try card. The built version is tried in the conversation, on the same page (W1, UXR "Trying the
 * agent"); a question on its way survives a reload and is sent again with the same request key, so it never becomes a second run (L1, L2,
 * Issue #129's fix for Studio's Try); before a build the Try tab is a neutral empty state, not a red error (I4); the designer's and the
 * agent's run cursors stay apart. */
const design = `/workspaces/${WS}/agent/design`;
const tryCard = (page: Page) => page.getByRole('region', { name: 'Try it' });

async function open(page: Page, state: JourneyState, step: Step) {
  moveTo(state, step);
  await page.goto(design);
  await expect(page.getByText('Help my customers with return questions from my shop website.')).toBeVisible({ timeout: 15_000 });
}

test('the built version is tried inside the conversation: one screen, one run, its answer in the card', async ({ page }) => {
  const state = await journeyHost(page, 'try');
  await open(page, state, 'try');
  await tryCard(page).getByRole('button', { name: 'Try it here' }).click();
  const box = tryCard(page).getByRole('textbox', { name: 'Message your agent' });
  await box.fill('Can I return worn shoes?');
  await box.press('Enter');
  await expect(tryCard(page)).toContainText('You can return shoes within 30 days.');
  expect(new URL(page.url()).pathname).toBe(design);                              // no second screen
  expect(new URL(page.url()).searchParams.get('try_run')).toBe('try-1');          // the agent's own cursor, apart from the designer's
  expect(new URL(page.url()).searchParams.get('brain_run')).toBeNull();
  expect(state.agentStarts.map(body => body.input)).toEqual(['Can I return worn shoes?']);
  expect(state.posts.filter(post => /\/designer\//.test(post.path))).toEqual([]);  // trying decides nothing
});

test('L1 and L2: a reload while the question is on its way shows the question, not the starters, and sends it again as the same run', async ({ page }) => {
  const state = await journeyHost(page, 'try');
  let release!: () => void;
  state.holdAgentStart = new Promise<void>(resolve => { release = resolve; });
  await open(page, state, 'try');
  await tryCard(page).getByRole('button', { name: 'Try it here' }).click();
  const box = tryCard(page).getByRole('textbox', { name: 'Message your agent' });
  await box.fill('Do sale items get a refund?');
  await box.press('Enter');
  await expect.poll(() => state.agentStarts.length).toBe(1);
  await page.reload();
  // the card opens by itself with the question shown as on its way; no starter questions stand in for it
  await expect(tryCard(page).getByRole('region', { name: 'Your message' })).toContainText('Do sale items get a refund?');
  await expect(tryCard(page).locator('[aria-label="Starter questions"]')).toHaveCount(0);
  await expect(tryCard(page).getByRole('textbox', { name: 'Message your agent' })).toHaveValue('');
  await expect.poll(() => state.agentStarts.length).toBe(2);
  release();
  await expect(tryCard(page)).toContainText('You can return shoes within 30 days.');
  const keys = new Set(state.agentStarts.map(body => body.request_key));
  expect(keys.size, 'the same request key: the host answers it with the same run').toBe(1);
});

test('I4 (done by the quick wins, pinned here): before a build there is no try card, and the Try tab is a calm empty state, never an error', async ({ page }) => {
  const state = await journeyHost(page, 'quiet');
  await open(page, state, 'quiet');
  await expect(tryCard(page)).toHaveCount(0);
  await page.goto(`/workspaces/${WS}/agent/try`);
  await expect(page.getByText('You can try it once the brain has built it.')).toBeVisible();
  await expect(page.getByRole('alert')).toHaveCount(0);
  await expect(page.getByText('Agent unavailable')).toHaveCount(0);
});

test('the try card in both themes and on a phone', async ({ page }) => {
  const dir = process.env.SHOT_DIR;
  if (!dir) test.skip();
  mkdirSync(dir!, { recursive: true });
  const state = await journeyHost(page, 'try');
  for (const theme of ['dark', 'light'] as const) for (const [width, height] of [[1440, 900], [390, 844]] as const) {
    await page.addInitScript(value => { localStorage.setItem('agentogami_theme', value); }, theme);
    await page.emulateMedia({ colorScheme: theme });
    await page.setViewportSize({ width, height });
    await open(page, state, 'try');
    await tryCard(page).getByRole('button', { name: 'Try it here' }).click();
    const box = tryCard(page).getByRole('textbox', { name: 'Message your agent' });
    await box.fill('Can I return worn shoes?');
    await box.press('Enter');
    await expect(tryCard(page)).toContainText('You can return shoes within 30 days.');
    await tryCard(page).scrollIntoViewIfNeeded();
    await page.waitForTimeout(600);
    await page.screenshot({ path: join(dir!, `try-${width}-${theme}.png`) });
  }
});
