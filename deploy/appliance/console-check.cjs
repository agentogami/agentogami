// The owner console in a headless browser against a fresh appliance (deploy/appliance/check.sh, case console-browser).
// Smoke mode: the stand-in model answers, so nothing is paid; the failed key test points at a closed port inside the
// container, so nothing leaves it. Prints one JSON line; screenshots go to <out dir>.
//
//   NODE_PATH=ui/node_modules node deploy/appliance/console-check.cjs http://127.0.0.1:<port> <out dir> <setup code>
const { chromium } = require('playwright');

const PASSPHRASE = 'the appliance owner pass';
const ROUTES = ['', 'conversations', 'usage', 'models', 'tools', 'quality', 'knowledge', 'channels', 'system', 'settings'];

(async () => {
  const [base, out, code] = process.argv.slice(2);
  const browser = await chromium.launch();
  const result = { steps: {} };
  const errors = [];
  const watch = page => {
    page.on('pageerror', error => errors.push(String(error)));
    page.on('console', message => {
      if (message.type() === 'error' && !/Failed to load resource/.test(message.text())) errors.push(message.text());
    });
  };
  const step = async (name, run) => {
    try { result.steps[name] = (await run()) ?? true; } catch (error) { result.steps[name] = `failed: ${String(error).split('\n')[0]}`; }
  };
  try {
    const context = await browser.newContext({ viewport: { width: 1440, height: 900 }, colorScheme: 'dark' });
    const page = await context.newPage();
    watch(page);
    await step('first_run', async () => {
      await page.goto(base + '/');  // the root opens the owner's console
      await page.getByRole('heading', { name: 'Set up your console' }).waitFor({ timeout: 30000 });
      if (new URL(page.url()).pathname !== '/console') throw new Error(`landed on ${page.url()}`);
      await page.screenshot({ path: `${out}/console-setup-dark-1440.png` });
      await page.getByLabel('Setup code').fill('WRNG-CODE-0000');
      await page.getByLabel('Passphrase', { exact: true }).fill(PASSPHRASE);
      await page.getByLabel('Passphrase again').fill(PASSPHRASE);
      await page.getByRole('button', { name: 'Set up console' }).click();
      await page.getByText('That code is wrong or already used').waitFor({ timeout: 15000 });
      await page.getByLabel('Setup code').fill(code);
      await page.getByRole('button', { name: 'Set up console' }).click();
      await page.getByRole('heading', { level: 1, name: 'Overview' }).waitFor({ timeout: 15000 });
      return 'set up through the page; a wrong code refused first';
    });
    await step('chat', async () => {
      const chat = await context.newPage();
      watch(chat);
      await chat.goto(base + '/chat');
      const input = chat.locator('textarea.chat-input').first();
      await input.waitFor({ timeout: 30000 });
      await input.fill('When do you open on Friday?');
      await chat.locator('button.chat-send').click();
      const reply = chat.locator('li.chat-turn--agent').filter({ hasText: 'Smoke reply' }).first();
      await reply.waitFor({ timeout: 90000 });
      await reply.locator('.chat-thumb').first().click();
      await reply.locator('.chat-thanks').waitFor({ timeout: 15000 });
      await chat.close();
      return 'asked on the chat page, answered, rated helpful';
    });
    await step('conversation', async () => {
      // The conversation list is live: the chat's turn shows within the list's refresh.
      await page.goto(base + '/console/conversations');
      const row = page.locator('.oc-conv-row').filter({ hasText: 'When do you open on Friday?' }).first();
      await row.waitFor({ timeout: 30000 });
      await row.click();
      const pane = page.getByRole('region', { name: 'The conversation' });
      await pane.locator('.oc-bubble--agent').filter({ hasText: 'Smoke reply' }).first().waitFor({ timeout: 15000 });
      await pane.getByRole('button', { name: 'Show steps' }).first().click();
      const timeline = pane.locator('.oc-timeline').first();
      await timeline.getByText('Asked the model').waitFor({ timeout: 15000 });
      await timeline.getByText('Answered').waitFor({ timeout: 15000 });
      await page.screenshot({ path: `${out}/console-conversation-dark-1440.png`, fullPage: true });
      return 'the turn, its answer and its steps';
    });
    await step('overview', async () => {
      await page.goto(base + '/console');
      await page.locator('.oc-lead').getByText('1 conversation').waitFor({ timeout: 30000 });
      await page.locator('.oc-feed').getByText('Answered').first().waitFor({ timeout: 30000 });
      return (await page.locator('.oc-lead').innerText()).slice(0, 200);
    });
    await step('failed_key_test', async () => {
      await page.goto(base + '/console/models');
      const card = page.locator('.oc-provider').filter({ hasText: 'Another OpenAI-compatible API' });
      await card.getByRole('button', { name: 'Add key' }).click();
      await card.getByLabel('Address').fill('http://127.0.0.1:9/v1');  // a closed port inside the container
      await card.getByLabel('API key').fill('sk-check-not-a-real-key-0000');
      await card.getByText('Test this key').click();
      await card.getByRole('button', { name: 'Test key' }).click();
      const failed = card.locator('.oc-probe li.is-bad');
      await failed.waitFor({ timeout: 30000 });
      const text = await failed.innerText();
      if (!/Reach the provider/.test(text) || !/No answer from this address/.test(text)) throw new Error(text);
      await page.screenshot({ path: `${out}/console-key-test-dark-1440.png`, fullPage: true });
      return text.replace(/\s+/g, ' ');
    });
    await step('approvals', async () => {
      await page.goto(base + '/console/tools');
      await page.getByText('No approval is waiting.').waitFor({ timeout: 15000 });
      return 'none waiting (this agent has no tool that asks); the decision path is ui/e2e/console.spec.ts';
    });
    await step('system', async () => {
      await page.goto(base + '/console/system');
      await page.getByRole('heading', { name: 'Everything is working' }).waitFor({ timeout: 30000 });
      await page.getByText('No backups yet.').waitFor({ timeout: 15000 });
      return 'healthy; no backup on a new volume';
    });
    await step('screens', async () => {
      const seen = {};
      for (const [theme, width] of [['dark', 1440], ['light', 390]]) {
        const view = await browser.newContext({ viewport: { width, height: 900 }, colorScheme: theme, storageState: await context.storageState() });
        await view.addInitScript(value => localStorage.setItem('agentogami_theme', value), theme);
        const screen = await view.newPage();
        watch(screen);
        for (const route of ROUTES) {
          await screen.goto(`${base}/console/${route}`);
          await screen.locator('#oc-main h1').waitFor({ timeout: 30000 });
          await screen.waitForFunction(() => !document.querySelector('.oc-skeleton'), null, { timeout: 30000 });
          const sideways = await screen.evaluate(() => document.documentElement.scrollWidth > window.innerWidth);
          const keys = /owner\.[a-z]/.test(await screen.locator('body').innerText());
          if (sideways || keys) throw new Error(`${route || 'overview'} ${theme} ${width}: ${sideways ? 'scrolls sideways' : 'shows a message key'}`);
          await screen.screenshot({ path: `${out}/console-${route || 'overview'}-${theme}-${width}.png`, fullPage: true });
        }
        seen[`${theme}-${width}`] = ROUTES.length;
        await view.close();
      }
      return seen;
    });
    await step('sign_out_and_in', async () => {
      await page.goto(base + '/console/settings');
      await page.getByRole('button', { name: 'Sign out' }).click();
      await page.getByRole('heading', { name: 'Sign in' }).waitFor({ timeout: 15000 });
      await page.getByLabel('Passphrase').fill(PASSPHRASE);
      await page.getByRole('button', { name: 'Sign in' }).click();
      await page.getByRole('heading', { level: 1, name: 'Settings' }).waitFor({ timeout: 15000 });
      return 'signed out, then in again';
    });
    await context.close();
  } finally {
    await browser.close();
  }
  result.page_errors = errors;
  result.all_pass = Object.values(result.steps).every(value => !String(value).startsWith('failed')) && errors.length === 0;
  console.log(JSON.stringify(result));
})().catch(error => { console.error(error); process.exit(1); });
