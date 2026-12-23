import { expect, test, type Page } from '@playwright/test';
import { join } from 'node:path';
import { journeyHost, WS } from './journey-fixtures';

/** Small faults a walk of a real deployment found, one test each, on the journey's mock host. With SHOT_DIR set, each test also
 * keeps one picture of the fixed screen (named by the fault's number). */
const agent = `/workspaces/${WS}/agent`;
const trigger = (page: Page) => page.locator('header.agent-page-heading .golive-trigger');
const menu = (page: Page) => page.getByRole('dialog', { name: 'Go live' });

async function shot(page: Page, name: string) {
  if (process.env.SHOT_DIR) await page.screenshot({ path: join(process.env.SHOT_DIR, `${name}.png`) });
}

test('2: the header control says it opens a review, and the open panel holds the one strong Go live button', async ({ page }) => {
  await page.setViewportSize({ width: 1440, height: 900 });
  const state = await journeyHost(page, 'built');
  await page.goto(`${agent}/design`);
  await expect(trigger(page)).toHaveAccessibleName('Review and go live', { timeout: 15_000 });
  await expect(trigger(page)).toHaveClass(/ui-button--primary/);
  await trigger(page).click();
  await expect(menu(page).getByRole('button', { name: 'Approve and go live', exact: true })).toBeVisible();
  await expect(page.locator('.ui-button--primary:visible').filter({ hasText: /go live/i })).toHaveCount(1);
  await expect(trigger(page)).not.toHaveClass(/ui-button--primary/);
  await shot(page, '02-header-opens-review');
  expect(state.posts).toEqual([]);
});
