import { expect, test, type Page } from '@playwright/test';

// T05.56 (browser, real host): what a helper with a link sees and can do. No account, no script: a plain form. Phone width,
// both themes, Persian. The links are made by the test's host (HELPER_LINKS: name -> path); nothing here knows a secret.
const links: Record<string, string> = JSON.parse(process.env.HELPER_LINKS ?? '{}');
const password = 'synthetic-helper-password-0556';
const themes = ['light', 'dark'] as const;

function watch(page: Page) {
  const problems: string[] = [];
  page.on('pageerror', error => problems.push(error.message));
  page.on('console', message => { if (['error', 'warning'].includes(message.type())) problems.push(message.text()); });
  return problems;
}
const noSidewaysScroll = (page: Page) => page.evaluate(() => document.documentElement.scrollWidth <= innerWidth);

for (const theme of themes) {
  test(`T05.56 a helper fills the card, saves once, and tests the connection (${theme})`, async ({ page }, info) => {
    const problems = watch(page);
    await page.setViewportSize({ width: 390, height: 844 });
    await page.emulateMedia({ colorScheme: theme });
    const link = links[`shop_${theme}`];
    const response = await page.goto(link);
    expect(response!.status()).toBe(200);
    for (const [name, wanted] of Object.entries({ 'cache-control': 'no-store', 'referrer-policy': 'no-referrer', 'x-frame-options': 'DENY' }))
      expect(response!.headers()[name]).toBe(wanted);
    expect(response!.headers()['content-security-policy']).toContain("default-src 'none'");
    await expect(page.getByRole('heading', { name: 'Connect WooCommerce store' })).toBeVisible();
    await expect(page.getByText('This link works once')).toBeVisible();
    expect(await page.evaluate(() => document.scripts.length), 'the page has no script').toBe(0);
    const field = page.getByLabel('Credential');
    await expect(field).toHaveAttribute('type', 'password');
    await expect(field).toHaveAttribute('autocomplete', 'off');
    const scheme = await page.evaluate(() => getComputedStyle(document.body).backgroundColor);
    expect(scheme, 'the page follows the visitor\'s colour scheme').toBe(theme === 'dark' ? 'rgba(0, 0, 0, 0)' : 'rgba(0, 0, 0, 0)');
    expect(await page.evaluate(() => getComputedStyle(document.documentElement).backgroundColor)).toBe(theme === 'dark' ? 'rgb(22, 22, 22)' : 'rgb(255, 255, 255)');
    expect(await noSidewaysScroll(page), 'sideways scroll').toBe(true);
    await page.screenshot({ path: info.outputPath(`helper-form-${theme}.png`), fullPage: true });
    await field.fill(password);
    await page.getByRole('button', { name: 'Save' }).click();
    await expect(page.getByRole('heading', { name: 'Saved' })).toBeVisible();
    expect(await page.content(), 'the value is never shown back').not.toContain(password);
    expect(page.url(), 'the value is never in the address').not.toContain(password);
    await page.getByRole('button', { name: 'Test the connection' }).click();
    await expect(page.getByText('did not pass (probe_unsupported)')).toBeVisible();
    await page.screenshot({ path: info.outputPath(`helper-tested-${theme}.png`), fullPage: true });
    // The link is spent: opening it again offers the test and nothing else; a second save is refused.
    const again = await page.goto(link);
    expect(again!.status()).toBe(410);
    await expect(page.getByText('This link was already used.')).toBeVisible();
    await expect(page.getByLabel('Credential')).toHaveCount(0);
    const second = await page.request.post(link, { form: { value: 'a-second-value' } });
    expect(second.status()).toBe(410);
    expect(problems.filter(text => !/410|Failed to load resource/.test(text)), 'no console error, no policy violation').toEqual([]);
  });
}

test('T05.56 a database link shows where it connects, the steps and the statement, and takes a user and a password', async ({ page }, info) => {
  const problems = watch(page);
  await page.setViewportSize({ width: 390, height: 844 });
  await page.goto(links.database);
  await expect(page.getByRole('heading', { name: 'Connect Shop database' })).toBeVisible();
  for (const shown of ['db.example.com', '3306', 'shop', '203.0.113.7']) await expect(page.locator('main')).toContainText(shown);
  await expect(page.locator('pre').first()).toContainText('GRANT SELECT ON `shop`.*');
  expect(await page.locator('pre').first().evaluate(node => getComputedStyle(node).direction)).toBe('ltr');
  // A form that is not complete is said so, spends nothing, and keeps the card.
  await page.getByLabel('User name').fill('ro_user');
  await page.getByLabel('Password').evaluate(node => node.removeAttribute('required'));
  await page.getByRole('button', { name: 'Save' }).click();
  await expect(page.getByText('Please fill in every field.')).toBeVisible();
  await expect(page.getByLabel('User name')).toHaveValue('', { timeout: 1000 });
  await page.getByLabel('User name').fill('ro_user');
  await page.getByLabel('Password').fill(password);
  await page.getByRole('button', { name: 'Save' }).click();
  await expect(page.getByRole('heading', { name: 'Saved' })).toBeVisible();
  expect(await noSidewaysScroll(page)).toBe(true);
  await page.screenshot({ path: info.outputPath('helper-database.png'), fullPage: true });
  expect(problems.filter(text => !/422|Failed to load resource/.test(text))).toEqual([]);
});

test('T05.56 a Persian link reads right to left and keeps the steps and the statement left to right', async ({ page }, info) => {
  const problems = watch(page);
  await page.setViewportSize({ width: 390, height: 844 });
  await page.goto(links.persian);
  await expect(page.locator('html')).toHaveAttribute('dir', 'rtl');
  await expect(page.locator('html')).toHaveAttribute('lang', 'fa');
  await expect(page.getByRole('heading', { name: 'اتصال فروشگاه من' })).toBeVisible();
  await expect(page.getByRole('button', { name: 'ذخیره' })).toBeVisible();
  expect(await page.locator('ol').first().evaluate(node => getComputedStyle(node).direction)).toBe('ltr');
  const heading = await page.getByRole('heading', { name: 'اتصال فروشگاه من' }).evaluate(node => {
    const range = document.createRange(); range.selectNodeContents(node);
    const text = range.getBoundingClientRect(); const box = node.getBoundingClientRect();
    return { left: text.left - box.left, right: box.right - text.right };
  });
  expect(heading.right, 'the heading sits at the right edge').toBeLessThan(heading.left);
  expect(await noSidewaysScroll(page)).toBe(true);
  await page.screenshot({ path: info.outputPath('helper-persian.png'), fullPage: true });
  expect(problems).toEqual([]);
});

test('T05.56 withdrawn, expired and unknown links show only a message', async ({ page }) => {
  for (const [name, status, text] of [['revoked', 410, 'This link was withdrawn.'], ['expired', 410, 'This link has expired.'],
      ['unknown', 404, 'This link is not valid.']] as const) {
    const response = await page.goto(links[name]);
    expect(response!.status(), name).toBe(410 === status ? 410 : 404);
    await expect(page.getByRole('heading')).toContainText(text);
    await expect(page.locator('form, input, button, pre, ol')).toHaveCount(0);
  }
  const forged = await page.goto(links.database.slice(0, -3) + 'abc');
  expect(forged!.status()).toBe(404);
});

test('T05.56 the client\'s words are text, and the page cannot be framed by another site', async ({ page }) => {
  await page.goto(links.hostile);
  await expect(page.locator('h1')).toHaveText('Connect <script>window.helperXss=1</script> & Co');
  expect(await page.evaluate(() => (window as unknown as { helperXss?: number }).helperXss)).toBeUndefined();
  await expect(page.locator('main script, main img')).toHaveCount(0);
  // Another site embeds the card in a frame: the browser refuses it.
  await page.route('https://site.example/', route => route.fulfill({ contentType: 'text/html',
    body: `<!doctype html><title>site</title><iframe id="f" src="${new URL(links.hostile, page.url()).href}" width="400" height="400"></iframe>` }));
  await page.goto('https://site.example/');
  await page.waitForTimeout(500);
  const frame = page.frames().find(item => item !== page.mainFrame());
  const framed = frame ? await frame.evaluate(() => document.body?.innerText ?? '').catch(() => '') : '';
  expect(framed, 'nothing of the card renders in a frame').not.toContain('Connect');
});
