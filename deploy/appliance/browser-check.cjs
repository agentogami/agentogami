// The chat page in a headless browser through the appliance's one port (deploy/appliance/check.sh, case "browser").
// Smoke mode: the stand-in model answers, so nothing is paid. Prints one JSON line; screenshots go to <out dir>.
//
//   NODE_PATH=ui/node_modules node deploy/appliance/browser-check.cjs http://127.0.0.1:<port> <out dir>
const { chromium } = require('playwright');

(async () => {
  const [base, out] = process.argv.slice(2);
  const browser = await chromium.launch();
  const result = {};
  try {
    for (const [name, viewport, scheme] of [['desktop-dark', { width: 1440, height: 900 }, 'dark'],
                                            ['phone-light', { width: 390, height: 844 }, 'light']]) {
      const context = await browser.newContext({ viewport, colorScheme: scheme });
      const page = await context.newPage();
      const errors = [];
      page.on('pageerror', error => errors.push(String(error)));
      page.on('console', message => { if (message.type() === 'error') errors.push(message.text()); });
      const response = await page.goto(base + '/chat');  // the root opens the owner's console (console-check.cjs)
      const run = { landed: new URL(page.url()).pathname, status: response.status(),
                    csp: (response.headers()['content-security-policy'] || '').slice(0, 40) };
      const input = page.locator('textarea.chat-input').first();
      await input.waitFor({ timeout: 30000 });
      await input.fill('What time do you open on Friday?');
      const began = Date.now();
      await page.locator('button.chat-send').click();
      const reply = page.locator('li.chat-turn--agent').filter({ hasText: 'Smoke reply' });
      await reply.first().waitFor({ timeout: 90000 });
      run.reply_seconds = (Date.now() - began) / 1000;
      run.reply = (await reply.first().innerText()).slice(0, 120);
      await page.screenshot({ path: `${out}/chat-${name}.png`, fullPage: true });
      run.page_errors = errors;
      result[name] = run;
      await context.close();
    }
    result.all_pass = Object.values(result).every(run => run.landed === '/chat' && run.status === 200 && run.reply
      && run.page_errors.length === 0);
  } finally {
    await browser.close();
  }
  console.log(JSON.stringify(result));
})().catch(error => { console.error(error); process.exit(1); });
