import { expect, test } from '@playwright/test';
import { mkdirSync } from 'node:fs';
import { join } from 'node:path';

/** Slice 1 of the Studio redesign: the three looks (/dev/looks) render for every screen, in light and dark, at 1440 and 390, with one aura
 * at most, no horizontal scroll on a phone and no request to the host. SHOT_DIR, when set, receives the pictures the owner chooses from. */
const LOOKS = ['a', 'b', 'c'] as const;
const SCREENS = ['talk', 'home', 'conversations'] as const;

test('the three looks render every screen in both themes and on a phone, with one aura and no writes', async ({ page }) => {
  test.setTimeout(180_000);
  const requests: string[] = [];
  page.on('request', request => { if (new URL(request.url()).pathname.startsWith('/api/') && request.method() !== 'GET') requests.push(request.url()); });
  await page.route(url => url.pathname.startsWith('/api/'), route => route.fulfill({ status: 404, json: { detail: 'not used' } }));
  const dir = process.env.SHOT_DIR;
  if (dir) mkdirSync(dir, { recursive: true });
  for (const theme of ['dark', 'light'] as const) {
    await page.addInitScript(value => { localStorage.setItem('agentogami_theme', value); }, theme);
    await page.emulateMedia({ colorScheme: theme });
    for (const [width, height] of [[1440, 900], [390, 844]] as const) {
      await page.setViewportSize({ width, height });
      for (const look of LOOKS) for (const screen of SCREENS) {
        await page.goto(`/dev/looks?look=${look}&screen=${screen}`);
        await expect(page.getByRole('main', { name: new RegExp(`: ${screen}$`) })).toBeVisible();
        expect(await page.locator('.beam').count(), 'one aura per screen').toBeLessThanOrEqual(1);
        expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1), `no sideways scroll ${look} ${screen} ${width}`).toBe(true);
        if (dir) {
          await page.screenshot({ path: join(dir, `look-${look}-${screen}-${width}-${theme}.png`) });
          // the rest of the screen: the page scrolls inside the shell, so a second picture shows its end
          if (await page.locator('.looks').evaluate(element => element.scrollHeight > element.clientHeight + 40)) {
            await page.locator('.looks').evaluate(element => { element.scrollTop = element.scrollHeight; });
            await page.screenshot({ path: join(dir, `look-${look}-${screen}-${width}-${theme}-end.png`) });
          }
        }
      }
    }
  }
  expect(requests).toEqual([]);
});
