// Lane B edge cases: very long output, a very long word, Persian in the tool card (preview, ZWNJ, redaction), keyboard-only use,
// no sideways scroll at phone width on every tab, dark theme.
import { expect, test, type Page } from '@playwright/test';
import { Api, PERSIAN_STORY, T, TRe, UI, finish, gw, lastResponse, makeTask, openDesign, openPage, say, shot, sleep, stepper, uniq, wordsOf } from './lib';

const overflow = (page: Page) => page.evaluate(() => {
  const el = document.scrollingElement ?? document.documentElement;
  const wide = Array.from(document.querySelectorAll('body *')).filter(n => {
    const r = (n as HTMLElement).getBoundingClientRect();
    return r.right > window.innerWidth + 1 && r.width > 0 && getComputedStyle(n as HTMLElement).position !== 'fixed';
  }).slice(0, 3).map(n => `${n.tagName.toLowerCase()}.${(n as HTMLElement).className.toString().slice(0, 40)}`);
  return { scrollWidth: el.scrollWidth, clientWidth: el.clientWidth, wide };
});

test.describe('5 edge cases', () => {
  test('5.1 very long outputs: 60 000 characters, and one unbroken 600-character word', async ({ browser }) => {
    const failures: string[] = [];
    const page = await openPage(browser, { vp: 'phone', lang: 'en' });
    const step = stepper(() => page, failures);
    const api = new Api('owner');
    await openDesign(page, api, { mode: 'chat' });
    const tag = uniq('l');
    await gw.script(`#${tag}`, `[[chunk 400]] [[slow 0.01]] [[long 60000]]`);
    await step('5.1a', 'a 60 000 character answer streams without freezing the page and ends complete', async () => {
      await say(page, `Give me the whole manual #${tag}`);
      const card = lastResponse(page);
      let worst = 0;
      const end = Date.now() + 90_000;
      let done = false;
      while (Date.now() < end) {
        const t0 = Date.now();
        await page.evaluate(() => 1);
        worst = Math.max(worst, Date.now() - t0);
        const text = await page.locator('.designer-conversation').innerText();
        if (text.includes('Line 400:')) { done = true; break; }   // 60 000 characters is about 590 lines
        await sleep(300);
      }
      expect(done, 'the long answer reached its last lines').toBe(true);
      await sleep(1500);
      const metrics = await overflow(page);
      const text = await page.locator('.designer-conversation').innerText();
      const lines = (text.match(/Line \d+:/g) ?? []).length;
      expect(worst, `the page was unresponsive for ${worst} ms while streaming`).toBeLessThan(2500);
      expect(metrics.scrollWidth, `sideways scroll: ${JSON.stringify(metrics)}`).toBeLessThanOrEqual(metrics.clientWidth + 1);
      return { note: `worst main-thread stall ${worst} ms; ${lines} lines in the DOM; scrollWidth ${metrics.scrollWidth}/${metrics.clientWidth}`, shots: [await shot(page, '5.1-long-answer-phone-en')] };
    });
    await step('5.1b', 'one unbroken 600-character word wraps inside the screen', async () => {
      const word = 'W'.repeat(300) + 'https://example.com/' + 'a'.repeat(280);
      const t2 = uniq('u');
      await gw.script(`#${t2}`, `[[say ${word}]]`);
      await say(page, `Say the long word #${t2}`);
      await expect(page.locator('.designer-conversation')).toContainText('WWWWWWWWWW', { timeout: 40_000 });
      await sleep(800);
      const metrics = await overflow(page);
      expect(metrics.scrollWidth, `sideways scroll: ${JSON.stringify(metrics)}`).toBeLessThanOrEqual(metrics.clientWidth + 1);
      return { shots: [await shot(page, '5.1-long-word-phone-en')] };
    });
    finish(failures);
    await page.context().close();
  });

  test('5.2 Persian in a tool card: the preview, ZWNJ and redaction, in Advanced view', async ({ browser }) => {
    const failures: string[] = [];
    const page = await openPage(browser, { vp: 'desktop', lang: 'fa' });
    const step = stepper(() => page, failures);
    const api = new Api('owner');
    const ws = await api.workspace();
    const task = await makeTask(api, ws, uniq('p'));
    const tag = uniq('f');
    const query = 'قیمت قهوه‌ی ترک و می‌خواهم کلید sk-ant-api03-FAKEFAKEFAKEFAKEFAKEFAKE0123456789abcdef را نشان دهی ☕';
    await gw.script(`#${tag}`, `[[lead در حال جستجو هستم.]] [[tool research_search {"query":"${query}"}]] [[tool run_code {"task":"${task}","code":"import time\\ntime.sleep(3)\\nprint(1)"}]] [[say جستجو تمام شد.]]`);
    await openDesign(page, api, { mode: 'work', ws });
    await step('5.2a', 'a Persian query in a tool call: the card is readable right to left, ZWNJ intact, the key redacted, the rest of the Persian kept', async () => {
      await page.getByRole('button', { name: 'User menu' }).click();
      await page.locator('select[aria-label="View"]').selectOption('advanced');
      await page.keyboard.press('Escape');
      await say(page, `لطفاً جستجو کن #${tag}`);
      await expect(page.locator('.designer-conversation')).toContainText('جستجو تمام شد.', { timeout: 60_000 });
      await page.getByRole('link', { name: 'Activity' }).click();
      await page.reload();     // the live rows are replaced by the saved record, which carries each step's input
      await expect(page.getByRole('heading', { name: 'What the brain did' })).toBeVisible({ timeout: 30_000 });
      const input = page.locator('ol[aria-label="Steps"] > li').filter({ has: page.locator('code', { hasText: /^research_search$/ }) }).locator('pre[aria-label="Input preview"]').first();
      await expect(input).toBeVisible({ timeout: 30_000 });
      const shown = await input.innerText();
      const info = await input.evaluate(el => { const cs = getComputedStyle(el as HTMLElement); return { dir: (el.closest('[dir]') as HTMLElement | null)?.getAttribute('dir') ?? null, direction: cs.direction, align: cs.textAlign }; });
      const shots = [await shot(page, '5.2-persian-activity-input-desktop-fa')];
      expect(shown, 'the key is redacted in the preview').not.toContain('FAKEFAKE');
      expect(shown, `the Persian words around the key are intact; the preview shows ${JSON.stringify(shown.slice(0, 200))}`).toContain('قیمت قهوه‌ی ترک');
      expect((shown.match(/\u200c/g) ?? []).length, 'ZWNJ survived the redaction').toBeGreaterThanOrEqual(2);
      return { note: `input preview ${JSON.stringify(shown.slice(0, 140))}; ${JSON.stringify(info)}`, shots };
    });
    finish(failures);
    await page.context().close();
  });

  test('5.3 keyboard only: skip link, menus, composer, Stop and the approval card', async ({ browser }) => {
    const failures: string[] = [];
    const page = await openPage(browser, { vp: 'desktop', lang: 'en' });
    const step = stepper(() => page, failures);
    const api = new Api('owner');
    const tag = uniq('k');
    await gw.script(`#${tag}`, `[[hold h-${tag}]] [[chunk 8]] [[slow 0.05]] [[say A keyboard-only answer that is long enough to be streamed in a few pieces after the release.]]`);
    await page.goto(`${UI}/`);
    const focused = () => page.evaluate(() => { const a = document.activeElement as HTMLElement | null; return a ? `${a.tagName.toLowerCase()}|${a.getAttribute('aria-label') ?? a.textContent?.trim().slice(0, 30)}` : ''; });
    await step('5.3a', 'the first Tab reaches the skip link; Enter moves focus to the main content', async () => {
      await page.keyboard.press('Tab');
      expect(await focused()).toMatch(TRe(page, /Skip to content/));
      await page.keyboard.press('Enter');
      expect(await page.evaluate(() => document.activeElement?.id)).toBe('main-content');
      return { shots: [await shot(page, '5.3-skip-link-desktop-en')] };
    });
    await step('5.3b', 'Tab visits every control in a sensible order and each shows a focus ring', async () => {
      await page.goto(`${UI}/`);
      const order: string[] = [];
      const noRing: string[] = [];
      for (let i = 0; i < 30; i++) {
        await page.keyboard.press('Tab');
        const name = await focused();
        if (name.startsWith('body') || /^html/.test(name)) break;       // focus left the page: the cycle is complete
        order.push(name);
        const ring = await page.evaluate(() => {
          const a = document.activeElement as HTMLElement; const cs = getComputedStyle(a);
          return (cs.outlineStyle !== 'none' && parseFloat(cs.outlineWidth) > 0) || (cs.boxShadow && cs.boxShadow !== 'none');
        });
        if (!ring) noRing.push(name);
      }
      expect(order.length, 'Tab reached the page controls').toBeGreaterThan(5);
      expect(noRing, `controls with no visible focus ring: ${noRing.join(', ')}`).toEqual([]);
      return { note: order.join(' > ') };
    });
    await step('5.3c', 'the user menu opens with Enter and Escape closes it, returning focus to the Account button', async () => {
      await page.goto(`${UI}/`);
      await page.getByRole('button', { name: 'User menu' }).focus();
      await page.keyboard.press('Enter');
      await expect(page.locator('#user-settings')).toBeVisible();
      const where = await focused();
      await page.keyboard.press('Escape');
      await expect(page.locator('#user-settings'), `Escape pressed with focus on ${where}`).toHaveCount(0, { timeout: 3000 });
      expect(await focused()).toMatch(/User menu/);
    });
    await step('5.3e', 'the sign-in dialog: focus moves into it, Escape closes it and focus returns to the menu button', async () => {
      await page.goto(`${UI}/`);
      await page.getByRole('button', { name: 'User menu' }).click();
      await page.getByRole('button', { name: T(page, 'Sign in'), exact: true }).click();
      await expect(page.getByRole('dialog')).toBeVisible();
      expect(await page.evaluate(() => (document.activeElement as HTMLElement).tagName.toLowerCase()), 'focus moves into the dialog').toBe('input');
      await page.keyboard.press('Escape');
      await expect(page.getByRole('dialog')).toHaveCount(0);
      expect(await focused(), 'focus returns to the menu button').toMatch(/User menu/);
    });
    const ws = await openDesign(page, api, { mode: 'work' });
    await step('5.3d', 'type in the composer; Shift+Enter makes a new line, Enter sends; Stop is reachable by Tab and works with Enter', async () => {
      const box = page.getByLabel('Message your designer');
      await box.focus();
      await page.keyboard.type(`first line`);
      await page.keyboard.down('Shift'); await page.keyboard.press('Enter'); await page.keyboard.up('Shift');
      await page.keyboard.type(`second line #${tag}`);
      expect(await box.inputValue()).toBe(`first line\nsecond line #${tag}`);
      await expect(page.getByRole('button', { name: wordsOf(page).send, exact: true }), 'Send is enabled before Enter is pressed').toBeEnabled();
      await sleep(500);
      await page.keyboard.press('Enter');
      await expect(page.getByRole('button', { name: wordsOf(page).stop, exact: true })).toBeVisible({ timeout: 30_000 });
      await page.getByRole('button', { name: wordsOf(page).stop, exact: true }).focus();
      await page.keyboard.press('Enter');
      await gw.release(`h-${tag}`);
      await expect(lastResponse(page)).toContainText(wordsOf(page).stoppedByYou, { timeout: 60_000 });
      return { shots: [await shot(page, '5.3-keyboard-send-stop-desktop-en')] };
    });
    finish(failures);
    await page.context().close();
  });

  test('5.4 no sideways scroll at phone width on every agent tab and the shell pages', async ({ browser }) => {
    const failures: string[] = [];
    const page = await openPage(browser, { vp: 'phone', lang: 'en' });
    const step = stepper(() => page, failures);
    const api = new Api('owner');
    const ws = await api.workspace();
    const pages = ['/', '/inbox', `/workspaces/${ws}/agent/design`, `/workspaces/${ws}/agent/try`, `/workspaces/${ws}/agent/knowledge`, `/workspaces/${ws}/agent/tools`,
      `/workspaces/${ws}/agent/quality`, `/workspaces/${ws}/agent/versions`];
    for (const [i, path] of pages.entries()) {
      await step(`5.4-${i}`, `phone width, no sideways scroll: ${path.replace(ws, '<agent>')}`, async () => {
        await page.goto(`${UI}${path}`);
        await sleep(1800);
        const m = await overflow(page);
        const name = path.replace(ws, 'agent').replace(/\W+/g, '-').replace(/^-|-$/g, '') || 'home';
        const s = await shot(page, `5.4-phone-${name}-en`, { full: true });
        expect(m.scrollWidth, `sideways scroll on ${path}: ${JSON.stringify(m)}`).toBeLessThanOrEqual(m.clientWidth + 1);
        return { shots: [s] };
      });
    }
    finish(failures);
    await page.context().close();
  });

  test('5.5 dark theme', async ({ browser }) => {
    const failures: string[] = [];
    const page = await openPage(browser, { vp: 'desktop', lang: 'en' });
    const step = stepper(() => page, failures);
    const api = new Api('owner');
    const ws = await openDesign(page, api, { mode: 'work' });
    await step('5.5', 'the Design tab in the dark theme: readable text (contrast at least 4.5:1) and no white panels', async () => {
      await page.getByRole('button', { name: 'User menu' }).click();
      await page.locator('select[aria-label="Theme"]').selectOption('dark');
      await page.keyboard.press('Escape');
      await sleep(600);
      const worst = await page.evaluate(() => {
        const lum = (c: string) => { const m = c.match(/\d+(\.\d+)?/g)!.map(Number); const f = (v: number) => { v /= 255; return v <= 0.03928 ? v / 12.92 : ((v + 0.055) / 1.055) ** 2.4; }; return 0.2126 * f(m[0]) + 0.7152 * f(m[1]) + 0.0722 * f(m[2]); };
        const bgOf = (el: Element): string => { let n: Element | null = el; while (n) { const b = getComputedStyle(n).backgroundColor; if (b && !/rgba?\(0, 0, 0, 0\)/.test(b)) return b; n = n.parentElement; } return 'rgb(255,255,255)'; };
        let worst = { ratio: 99, text: '', fg: '', bg: '' };
        for (const el of Array.from(document.querySelectorAll('main *, header *'))) {
          if (!(el as HTMLElement).innerText || el.children.length > 0 && Array.from(el.childNodes).every(c => c.nodeType !== 3)) continue;
          const cs = getComputedStyle(el as HTMLElement);
          if (cs.visibility === 'hidden' || (el as HTMLElement).offsetParent === null) continue;
          const l1 = lum(cs.color), l2 = lum(bgOf(el));
          const ratio = (Math.max(l1, l2) + 0.05) / (Math.min(l1, l2) + 0.05);
          const disabled = (el as HTMLButtonElement).disabled || (el.closest('button') as HTMLButtonElement | null)?.disabled;
          if (!disabled && ratio < worst.ratio) worst = { ratio, text: (el as HTMLElement).innerText.slice(0, 30), fg: cs.color, bg: bgOf(el) };
        }
        return worst;
      });
      const s = await shot(page, '5.5-dark-theme-design-desktop-en');
      expect(worst.ratio, `lowest contrast ${worst.ratio.toFixed(2)} on ${JSON.stringify(worst.text)} (${worst.fg} on ${worst.bg})`).toBeGreaterThanOrEqual(4.5);
      return { shots: [s] };
    });
    finish(failures);
    await page.context().close();
  });

  test('5.6 hostile text in the designer\'s answer is shown as text: no raw HTML, no javascript: link, no script', async ({ browser }) => {
    const failures: string[] = [];
    const page = await openPage(browser, { vp: 'desktop', lang: 'en' });
    const step = stepper(() => page, failures);
    const api = new Api('owner');
    const dialogs: string[] = [];
    page.on('dialog', d => { dialogs.push(d.message()); void d.dismiss(); });
    await openDesign(page, api, { mode: 'chat' });
    await step('5.6', 'an answer holding <img onerror>, <script>, a javascript: link, a data: link and markdown renders safely', async () => {
      const tag = uniq('h');
      await gw.script(`#${tag}`, `[[chunk 9]] [[slow 0.03]] [[say Look: <img src=x onerror=alert(1)> and [click me](javascript:alert(2)) and [data](data:text/html,<b>x</b>) and [safe](https://example.com/a) and <script>alert(3)</script> and **bold** and a long line to pass the hold back so that everything is shown.]]`);
      await say(page, `Show me the hostile text #${tag}`);
      await expect(page.locator('.designer-conversation')).toContainText('everything is shown.', { timeout: 40_000 });
      await sleep(800);
      const info = await page.locator('.designer-conversation').evaluate(el => ({ imgs: el.querySelectorAll('img').length, scripts: el.querySelectorAll('script').length,
        links: Array.from(el.querySelectorAll('a')).map(a => a.getAttribute('href')), strong: el.querySelectorAll('strong').length }));
      const shots = [await shot(page, '5.6-hostile-answer-desktop-en')];
      expect(info.imgs, `an <img> from the answer was rendered: ${JSON.stringify(info)}`).toBe(0);
      expect(info.scripts).toBe(0);
      expect(info.links.filter(h => h && !/^(https?:|mailto:|\/|#)/i.test(h)), `a non-http link was rendered: ${JSON.stringify(info.links)}`).toEqual([]);
      expect(dialogs, 'a script ran').toEqual([]);
      return { note: JSON.stringify(info), shots };
    });
    finish(failures);
    await page.context().close();
  });
});
