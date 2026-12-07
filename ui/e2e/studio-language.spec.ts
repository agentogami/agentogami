import { expect, test } from '@playwright/test';

// T05.57b: Studio's language setting. Persian turns Studio's own words Persian and the Simple surfaces right to left;
// English stays as before; Advanced stays English and left to right; the client's and the agent's words are never changed.
// Phone width, both themes.
const themes = ['light', 'dark'] as const;
const fixture = '/e2e/studio-language.html';

for (const theme of themes) {
  test(`T05.57b a Persian setting translates Studio's words only, right to left, and Advanced stays English (${theme})`, async ({ page }, info) => {
    const errors: string[] = [];
    page.on('pageerror', error => errors.push(error.message));
    await page.setViewportSize({ width: 390, height: 844 });
    await page.addInitScript(value => { localStorage.setItem('agentogami_theme', value); localStorage.setItem('agentogami_studio_language', 'fa'); }, theme);
    await page.emulateMedia({ colorScheme: theme });
    await page.goto(fixture);
    const blueprint = page.getByLabel('نقشهٔ زندهٔ دستیار');
    await expect(blueprint).toBeVisible();
    await expect(blueprint).toHaveAttribute('dir', 'rtl');
    await expect(blueprint).toHaveAttribute('lang', 'fa');
    await expect(blueprint.getByRole('heading', { name: 'دستیار شما' })).toBeVisible();
    await expect(blueprint.getByText('آمادهٔ ساخت: ۲ از ۶')).toBeVisible();
    await expect(blueprint.getByText('۳ تأیید یا پرسش در گفتگو یا صندوق ورودی منتظر پاسخ شماست.')).toBeVisible();
    await expect(page.getByLabel('کاشی اتصال‌ها')).toContainText('نیاز به شما');
    await expect(page.getByRole('button', { name: 'افزودن کلید' })).toBeVisible();
    await expect(blueprint.locator('.blueprint-stage-name')).toHaveText(['توصیف', 'طراحی', 'ساخت', 'آزمایش', 'فعال', 'Archive']); // a stage this build has no word for shows its key
    // The question card is Persian chrome around the agent's own words, which are untouched.
    const card = page.getByLabel('پرسش‌های دستیار شما');
    await expect(card).toHaveAttribute('dir', 'rtl');
    await expect(card.getByText('این نوبت تمام شد. پاسخ شما نوبت بعد را آغاز می‌کند.')).toBeVisible();
    await expect(card.getByText('Do you sell')).toBeVisible();
    await expect(card.getByRole('button', { name: 'Online (پیشنهادی)' })).toBeVisible();
    await expect(card.getByRole('button', { name: 'آنلاین (پیشنهادی)' })).toBeVisible();
    await expect(card.getByRole('button', { name: 'ارسال پاسخ' })).toBeVisible();
    // Client and agent content is shown exactly as written: no machine translation.
    await expect(blueprint.getByText('Answer order questions for ORD-123')).toBeVisible();
    await expect(blueprint.getByText('Return policy page')).toBeVisible();
    await expect(blueprint.getByText('آدرس سایت شما')).toBeVisible();
    await expect(page.getByText('Summary of design')).toBeVisible();
    // Advanced stays English and left to right inside the same page.
    const advanced = page.locator('.advanced-sample');
    await expect(advanced).toHaveAttribute('dir', 'ltr');
    await expect(advanced).toContainText('Raw spec, English only');
    expect(await advanced.evaluate(node => getComputedStyle(node).direction)).toBe('ltr');
    // Phone width: nothing scrolls sideways.
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), 'sideways scroll').toBe(true);
    await page.screenshot({ path: info.outputPath(`language-persian-${theme}.png`), fullPage: true });
    expect(errors).toEqual([]);
  });
}

test('T05.57b the setting switches to English, is remembered, and Automatic follows the browser', async ({ page, browser }) => {
  await page.setViewportSize({ width: 390, height: 844 });
  await page.addInitScript(() => { if (!localStorage.getItem('agentogami_studio_language')) localStorage.setItem('agentogami_studio_language', 'fa'); });
  await page.goto(fixture);
  await expect(page.getByLabel('نقشهٔ زندهٔ دستیار')).toBeVisible();
  const select = page.getByLabel('Language');
  await expect(select).toHaveValue('fa');
  await select.selectOption('en');
  await expect(page.getByLabel('Live blueprint')).toHaveAttribute('dir', 'ltr');
  await expect(page.getByRole('heading', { name: 'Your agent' })).toBeVisible();
  await expect(page.getByLabel('Questions from your agent').getByRole('button', { name: 'Send answer' })).toBeVisible();
  expect(await page.evaluate(() => localStorage.getItem('agentogami_studio_language'))).toBe('en');
  // The agent's Persian question is not changed either way, and reads right to left from its own text.
  await expect(page.getByText('محصولات شما کجا فروخته می‌شوند؟')).toBeVisible();
  await page.reload();
  await expect(page.getByLabel('Live blueprint')).toBeVisible();
  await expect(select).toHaveValue('en');
  // Automatic: a Persian browser gets Persian, an English browser gets English, a language with no file gets English.
  for (const [locale, heading] of [['fa-IR', 'دستیار شما'], ['en-US', 'Your agent'], ['de-DE', 'Your agent']] as const) {
    const context = await browser.newContext({ locale, viewport: { width: 390, height: 844 } });
    const fresh = await context.newPage();
    await fresh.goto(`http://127.0.0.1:${new URL(page.url()).port}${fixture}`);
    await expect(fresh.getByRole('heading', { name: heading })).toBeVisible();
    await context.close();
  }
});

test('T05.57b without a language provider the cards are exactly as before (English, no forced direction)', async ({ page }) => {
  await page.goto('/e2e/rtl-cards.html');
  await expect(page.getByLabel('Questions from your agent')).toBeVisible();
  await expect(page.getByLabel('Live blueprint')).not.toHaveAttribute('lang', /.*/);
});
