import { expect, test, type Page } from '@playwright/test';
import { persian } from './e2e-b-lib';
import { journeyHost, liveView, moveTo, WS } from './journey-fixtures';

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

// A stopped agent was live before. Its cards say so (the widget card already did), never "Not live yet".
const STOPPED = () => liveView({ status: 'stopped', can_start: true, version: { name: 'Returns helper', version: 'v1', spec_hash: 'sha256:x' } });

test('a stopped agent: its API and MCP cards say it is stopped, as the widget card does, not "Not live yet"', async ({ page }) => {
  const state = await journeyHost(page, 'live');
  state.live = STOPPED();
  await page.route('**/api/workspaces/*/connect', route => route.fulfill({ json: { state: 'not_live', agent: null, base_url: null, mcp_url: null, limits: null } }));
  await page.goto(`${root}use`);
  await ready(page);
  await expect(page.getByRole('article', { name: 'Website widget' }).getByText('The agent is stopped.')).toBeVisible();
  for (const card of ['API', 'MCP']) {
    const article = page.getByRole('article', { name: card, exact: true });
    await expect(article.getByText('The agent is stopped. Its address and keys come back when you start it again.')).toBeVisible();
    await expect(article).not.toContainText('Not live yet');
  }
});

test('an agent that was never live keeps "Not live yet" on its API card', async ({ page }) => {
  const state = await journeyHost(page, 'built');
  state.live = liveView({ status: 'not_live' });
  await page.route('**/api/workspaces/*/connect', route => route.fulfill({ json: { state: 'not_live', agent: null, base_url: null, mcp_url: null, limits: null } }));
  await page.goto(`${root}use`);
  await ready(page);
  await expect(page.getByRole('article', { name: 'API', exact: true }).getByText('Not live yet')).toBeVisible();
});

test('User Chats of a stopped agent says the chats are kept until it starts again, not "not live yet"', async ({ page }) => {
  const state = await journeyHost(page, 'live');
  state.live = STOPPED();
  await page.route(url => url.pathname.endsWith(`/${WS}/conversations`), route => route.fulfill({ json: { items: [], next_cursor: null,
    live: { state: 'unavailable', reason: 'not_live', message: 'This agent is not live, so it has no live conversations.' }, test: { state: 'ok' } } }));
  await page.goto(`${root}conversations`);
  await ready(page);
  await expect(page.getByText('This agent is stopped, so its customer conversations cannot be read now. They are kept, and come back when you start it again.')).toBeVisible();
  await expect(page.getByText('not live yet')).toHaveCount(0);
});
