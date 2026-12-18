import { expect, test, type Page } from '@playwright/test';
import { persian } from './e2e-b-lib';
import { journeyHost, moveTo, WS } from './journey-fixtures';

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

// The header's "Talk to your agent" depends on the live agent's facts only (public link on, or the team chat ready), never on the theme
// or the language. In the walk's light shot it looked missing because the open Go live menu sat over it.
for (const [look, language, name] of [['light', 'en', 'Talk to your agent'], ['dark', 'en', 'Talk to your agent'], ['warm', 'en', 'Talk to your agent'], ['light', 'fa', 'گفتگو با دستیار']] as const) {
  test(`the live agent's header offers where to talk to it in ${look} ${language}`, async ({ page }) => {
    if (language === 'fa') await persian(page);
    const state = await journeyHost(page, 'live');
    moveTo(state, 'live');
    state.live = { ...state.live, public_link: 'on' };
    await page.goto(`${root}design`);
    await ready(page);
    await page.evaluate(value => { document.documentElement.dataset.theme = value; }, look);
    await expect(page.getByRole('region', { name: language === 'fa' ? /.+/ : 'Where things stand' }).getByRole('link', { name })).toBeVisible();
  });
}
