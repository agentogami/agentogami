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

// Seven languages: the picker offers a language only once its message files exist, a browser language picks the default on a first
// visit, and adding a language adds no code. Spanish is the first new one; Arabic joins Persian as right to left.
test('the picker offers each language that has message files, in its own name, and no other', async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 844 });
  await page.goto(fixture);
  const select = page.getByLabel('Language');
  await expect(select).toBeVisible();
  const offered = await select.locator('option').evaluateAll(options => options.map(option => [(option as HTMLOptionElement).value, option.textContent]));
  expect(offered).toEqual([['en', 'English'], ['fa', 'فارسی'], ['es', 'Español'], ['ko', '한국어'], ['ja', '日本語'], ['zh-CN', '简体中文'], ['fr', 'Français'], ['ar', 'العربية']]);
});

test('Spanish: the picker switches Studio to Spanish, left to right, and the choice is remembered', async ({ page }) => {
  const errors: string[] = [];
  page.on('pageerror', error => errors.push(error.message));
  await page.setViewportSize({ width: 390, height: 844 });
  await page.addInitScript(() => { if (!localStorage.getItem('agentogami_studio_language')) localStorage.setItem('agentogami_studio_language', 'en'); });
  await page.goto(fixture);
  await page.getByLabel('Language').selectOption('es');
  const blueprint = page.getByLabel('Plano en tiempo real');
  await expect(blueprint).toBeVisible();
  await expect(blueprint).toHaveAttribute('dir', 'ltr');
  await expect(blueprint).toHaveAttribute('lang', 'es');
  await expect(blueprint.getByRole('heading', { name: 'Tu agente' })).toBeVisible();
  await expect(page.getByRole('button', { name: 'Enviar respuesta' })).toBeVisible();
  await expect(page.locator('html')).toHaveAttribute('lang', 'es');
  await expect(page.locator('html')).toHaveAttribute('dir', 'ltr');
  // The agent's own words stay as written; Advanced stays English.
  await expect(page.getByText('Do you sell')).toBeVisible();
  await expect(page.locator('.advanced-sample')).toContainText('Raw spec, English only');
  expect(await page.evaluate(() => localStorage.getItem('agentogami_studio_language'))).toBe('es');
  await page.reload();
  await expect(page.getByLabel('Language')).toHaveValue('es');
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), 'sideways scroll').toBe(true);
  expect(errors).toEqual([]);
});

test('right to left: switching to Persian turns the page right to left, and back to Spanish turns it left to right', async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 844 });
  await page.addInitScript(() => { if (!localStorage.getItem('agentogami_studio_language')) localStorage.setItem('agentogami_studio_language', 'es'); });
  await page.goto(fixture);
  await expect(page.getByLabel('Plano en tiempo real')).toHaveAttribute('dir', 'ltr');
  await page.getByLabel('Language').selectOption('fa');
  await expect(page.getByLabel('نقشهٔ زندهٔ دستیار')).toHaveAttribute('dir', 'rtl');
  await expect(page.locator('html')).toHaveAttribute('dir', 'rtl');
  await page.getByLabel('Language').selectOption('es');
  await expect(page.getByLabel('Plano en tiempo real')).toHaveAttribute('dir', 'ltr');
  await expect(page.locator('html')).toHaveAttribute('dir', 'ltr');
});

test('a first visit follows the browser language when Studio has it, and falls back to English when it does not', async ({ browser, baseURL }) => {
  for (const [locale, heading] of [['es-ES', 'Tu agente'], ['es-MX', 'Tu agente'], ['fa-IR', 'دستیار شما'], ['en-GB', 'Your agent'],
    ['fr-FR', 'Votre agent'], ['zh-CN', '你的智能体'], ['zh-TW', '你的智能体'], ['ar-EG', 'وكيلك'], ['ko-KR', '내 에이전트'], ['ja-JP', 'あなたのエージェント'],
    ['de-DE', 'Your agent']] as const) { // German is not offered, so it falls back to English
    const context = await browser.newContext({ locale, viewport: { width: 390, height: 844 } });
    const fresh = await context.newPage();
    await fresh.goto(`${baseURL}${fixture}`);
    await expect(fresh.getByRole('heading', { name: heading }), locale).toBeVisible();
    await context.close();
  }
});

test('language matching: a regional tag finds its language, every Chinese tag finds zh-CN, right-to-left includes Arabic and Persian', async ({ page }) => {
  await page.goto(fixture);
  const result = await page.evaluate(`(async () => {
    const languages = await import('/src/i18n/languages.ts');
    const i18n = await import('/src/i18n/index.tsx');
    const offered = ['en', 'fa', 'es', 'zh-CN', 'fr'];
    return {
      names: languages.supportedLanguages.map(language => language.name),
      match: ['es-MX', 'fr-CA', 'zh', 'zh-Hans', 'zh-TW', 'zh-cn', 'de-DE', 'ko'].map(tag => languages.matchLanguage(tag, offered) ?? null),
      none: languages.matchLanguage('zh-TW', ['en', 'fr']) ?? null,
      offered: languages.offeredLanguages(['fr', 'en', 'zh-CN']),
      directions: ['ar', 'ar-EG', 'fa', 'es', 'ja', 'zh-CN'].map(code => i18n.directionOf(code)),
      fallback: i18n.translate('es', 'a key nobody wrote'),
    };
  })()`) as { names: string[]; match: Array<string | null>; none: string | null; offered: string[]; directions: string[]; fallback: string };
  expect(result.names).toEqual(['English', 'فارسی', 'Español', '한국어', '日本語', '简体中文', 'Français', 'العربية']);
  expect(result.match).toEqual(['es', 'fr', 'zh-CN', 'zh-CN', 'zh-CN', 'zh-CN', null, null]);
  expect(result.none).toBeNull();
  expect(result.offered).toEqual(['en', 'zh-CN', 'fr']); // the supported list's order, not the order found
  expect(result.directions).toEqual(['rtl', 'rtl', 'rtl', 'ltr', 'ltr', 'ltr']);
  expect(result.fallback).toBe('a key nobody wrote');
});

// Lazy languages: English is in the page, any other language is its own file, fetched only when it is chosen.
test('a language is fetched only when it is chosen, before the page shows, and a failed fetch leaves Studio in English', async ({ page }) => {
  const fetched: string[] = [];
  page.on('request', request => { const name = new URL(request.url()).pathname.split('/').pop() ?? ''; if (/lang-(es|fa)|messages\/(?:[\w.-]+\.)?(es|fa)\.json/.test(request.url())) fetched.push(name); });
  await page.setViewportSize({ width: 390, height: 844 });
  await page.addInitScript(() => localStorage.setItem('agentogami_studio_language', 'en'));
  await page.goto(fixture);
  await expect(page.getByRole('heading', { name: 'Your agent' })).toBeVisible();
  expect(fetched, 'English alone loads no other language').toEqual([]);
  await page.getByLabel('Language').selectOption('es');
  await expect(page.getByRole('heading', { name: 'Tu agente' })).toBeVisible();
  expect(fetched.length, 'Spanish was fetched when chosen').toBeGreaterThan(0);
  expect(fetched.every(name => !/fa/.test(name)), 'Persian was not fetched').toBe(true);

  // A remembered language is loaded before the first render: the page never shows English first.
  const seen: string[] = [];
  const fresh = await page.context().newPage();
  await fresh.addInitScript(() => {
    localStorage.setItem('agentogami_studio_language', 'es');
    new MutationObserver(() => { for (const heading of document.querySelectorAll('h1,h2,h3,h4')) if (/^(Your agent|Tu agente)$/.test(heading.textContent ?? '')) ((window as unknown as { seen?: string[] }).seen ??= []).push(heading.textContent!); })
      .observe(document, { childList: true, subtree: true });
  });
  await fresh.goto(fixture);
  await expect(fresh.getByRole('heading', { name: 'Tu agente' })).toBeVisible();
  seen.push(...(await fresh.evaluate(() => (window as unknown as { seen?: string[] }).seen ?? [])));
  expect(seen.filter(heading => heading === 'Your agent'), 'no English heading before the Spanish one').toEqual([]);

  // The Persian file cannot be fetched: choosing it changes nothing and Studio stays as it was.
  await page.route(/lang-fa|messages\/(?:[\w.-]+\.)?fa\.json/, route => route.abort());
  await page.getByLabel('Language').selectOption('fa');
  await expect(page.getByRole('heading', { name: 'Tu agente' })).toBeVisible();
  await expect(page.getByLabel('Language')).toHaveValue('es');
  expect(await page.evaluate(() => localStorage.getItem('agentogami_studio_language'))).toBe('es');

  // A remembered language that cannot be fetched: Studio opens in English, left to right.
  const broken = await page.context().newPage();
  await broken.route(/lang-fa|messages\/(?:[\w.-]+\.)?fa\.json/, route => route.abort());
  await broken.addInitScript(() => localStorage.setItem('agentogami_studio_language', 'fa'));
  await broken.goto(fixture);
  await expect(broken.getByRole('heading', { name: 'Your agent' })).toBeVisible();
  await expect(broken.locator('html')).toHaveAttribute('dir', 'ltr');
});
