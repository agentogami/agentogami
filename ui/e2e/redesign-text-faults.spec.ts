import { expect, test, type Page } from '@playwright/test';
import { journeyHost, WS } from './journey-fixtures';

/** Wrong words and wrong states found by walking Studio as an ordinary account. Each test names the sentence the person read and
 * what is true instead. Fixture host at the network edge, as in the other redesign specs. */
const root = `/workspaces/${WS}/agent/`;
const ready = (page: Page) => expect(page.getByRole('heading', { level: 1 })).toHaveText('Returns helper', { timeout: 15_000 });

test('Settings: an agent with no documents does not say "Nothing read yet", it says what it answers from', async ({ page }) => {
  await journeyHost(page, 'live');
  await page.goto(`${root}settings`);
  await ready(page);
  const block = page.getByRole('region', { name: 'What it knows and can reach', exact: true });
  await expect(block.getByText('No documents or pages added. It answers from its instructions.')).toBeVisible();
  await expect(page.getByText('Nothing read yet')).toHaveCount(0);
});

test('the theme choices are named plainly: Light, Warm, Dark', async ({ page }) => {
  await journeyHost(page, 'live');
  await page.goto('/');
  await page.getByRole('button', { name: 'User menu', exact: true }).click();
  const themes = page.locator('#user-settings').getByRole('group', { name: 'Theme' }).getByRole('button');
  await expect(themes).toHaveText(['Light', 'Warm', 'Dark']);
  await expect(page.getByText('Porcelain')).toHaveCount(0);
});
