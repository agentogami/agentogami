import { expect, test } from '@playwright/test';
import { mkdirSync } from 'node:fs';
import { join } from 'node:path';
import { journeyHost, moveTo, WS } from './journey-fixtures';
import { persian } from './e2e-b-lib';

// One name for the assistant that builds agents: the chat header, the test report card, the go-live failure card and Home say Brain and never designer (read as text, then photographed into SHOTS_DIR).
const dir = process.env.SHOTS_DIR ?? join(process.cwd(), '../build/brain-rename-shots');
const design = `/workspaces/${WS}/agent/design`;

test('the four screens say Brain and never designer', async ({ page }) => {
  mkdirSync(dir, { recursive: true });
  await page.setViewportSize({ width: 1440, height: 1000 });
  await page.emulateMedia({ reducedMotion: 'reduce' });
  // 1. the agent page with the chat header, and 2. the test report card with its button
  const state = await journeyHost(page, 'built');
  moveTo(state, 'built');
  await page.goto(design);
  await expect(page.getByText('Help my customers with return questions from my shop website.')).toBeVisible({ timeout: 15_000 });
  await expect(page.locator('.studio-pane-title')).toHaveText('Brain');
  await page.waitForTimeout(500);
  await page.screenshot({ path: join(dir, '1-agent-page-chat-header.png') });
  const report = page.getByRole('region', { name: 'Test report' }).first();
  await expect(report.getByRole('button', { name: 'Ask Brain to fix' })).toBeVisible();
  await report.scrollIntoViewIfNeeded();
  await report.screenshot({ path: join(dir, '2-test-report-card.png') });
  const seen = (await page.locator('body').innerText()) + (await page.locator('[aria-label]').evaluateAll(nodes => nodes.map(node => node.getAttribute('aria-label')).join(' ')));
  expect(seen).not.toMatch(/designer/i);
  // 3. the go-live failure card, knowledge too large
  moveTo(state, 'going-live');
  state.live = { ...state.live, status: 'failed', can_start: true, refusal_cause: 'knowledge',
    reason: 'The agent could not be packaged: knowledge: the corpus is over the package size limit.' } as typeof state.live;
  await page.goto(design);
  const card = page.getByRole('region', { name: 'Go live' });
  await expect(card.locator('.live-reason')).toContainText('its knowledge is too large to package');
  await expect(card.locator('.live-reason')).toContainText('Remove some documents or pages in Knowledge, then press Start again.');
  await card.scrollIntoViewIfNeeded();
  await page.waitForTimeout(300);
  await page.screenshot({ path: join(dir, '3-go-live-failure-card.png') });
  expect((await card.innerText())).not.toMatch(/designer/i);
  // 3b. a model-setting cause keeps the rebuild line, reworded
  state.live = { ...state.live, refusal_cause: 'model' } as typeof state.live;
  await page.goto(design);
  await expect(page.getByRole('region', { name: 'Go live' }).locator('.live-reason')).toContainText('Ask the Brain to rebuild it.');
  await page.getByRole('region', { name: 'Go live' }).screenshot({ path: join(dir, '3b-go-live-failure-card-model.png') });
  // 4. Home
  await page.goto('/');
  await expect(page.getByRole('textbox', { name: 'Talk to Brain' })).toBeVisible({ timeout: 15_000 });
  await page.waitForTimeout(500);
  await page.screenshot({ path: join(dir, '4-home.png') });
  const home = (await page.locator('body').innerText()) + (await page.locator('[aria-label],[placeholder]').evaluateAll(nodes => nodes.map(node => `${node.getAttribute('aria-label')} ${node.getAttribute('placeholder')}`).join(' ')));
  expect(home).not.toMatch(/designer/i);
});

// Persian says مغز, the word its admin pages use, in the same places; طراحی (design, the noun) is another word and stays.
const oldPersian = /طراح(?!ی)/;

test('the Persian tab and the same screens say مغز and never طراح', async ({ page }) => {
  mkdirSync(dir, { recursive: true });
  await page.setViewportSize({ width: 1440, height: 1000 });
  await page.emulateMedia({ reducedMotion: 'reduce' });
  await persian(page);
  const words = () => page.locator('body').innerText();
  const state = await journeyHost(page, 'built');
  moveTo(state, 'built');
  await page.goto(design);
  await expect(page.getByRole('link', { name: 'گفتگو با مغز', exact: true })).toBeVisible({ timeout: 15_000 });
  await expect(page.locator('.studio-pane-title')).toHaveText('مغز');
  await expect(page.getByRole('button', { name: 'از مغز بخواهید برطرف کند', exact: true }).first()).toBeVisible();
  await page.waitForTimeout(500);
  await page.screenshot({ path: join(dir, '5-persian-agent-page.png') });
  expect(await words()).not.toMatch(oldPersian);
  moveTo(state, 'going-live');
  state.live = { ...state.live, status: 'failed', can_start: true, refusal_cause: 'model', reason: 'The model role is not set.' } as typeof state.live;
  await page.goto(design);
  await expect(page.locator('.live-reason').first()).toContainText('از مغز بخواهید آن را دوباره بسازد.');
  expect(await words()).not.toMatch(oldPersian);
  await page.goto('/');
  await expect(page.getByRole('textbox', { name: 'گفتگو با مغز' })).toBeVisible({ timeout: 15_000 });
  await page.waitForTimeout(500);
  await page.screenshot({ path: join(dir, '6-persian-home.png') });
  expect(await words()).not.toMatch(oldPersian);
});
