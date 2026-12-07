import { expect, test, type Page } from '@playwright/test';
import { WS, mockHost, runResult, sseStream } from './e2e-b-lib';

// The "Skip to content" link is for keyboard users: it shows only while it has keyboard focus. A finished brain run in the Designer
// must neither focus it nor leave it over the conversation, and Tab from the page start still reaches it.
// Hidden means clipped away (paints nothing in any capture); shown means keyboard focus took the clip off.
const clipped = (page: Page) => page.evaluate(() => getComputedStyle(document.querySelector('.shell-skip')!).clipPath !== 'none');
const WIDTHS = [{ width: 390, height: 800 }, { width: 768, height: 900 }, { width: 1280, height: 900 }];

for (const size of WIDTHS) for (const way of ['keyboard', 'mouse'] as const) {
  test(`a run sent by ${way} at ${size.width} px and finished leaves the skip link out of sight`, async ({ page }) => {
    await page.setViewportSize(size);
    const host = await mockHost(page);
    const events = await sseStream(page);
    try {
      await page.goto(`/workspaces/${WS}/agent/design`);
      const skip = page.getByRole('link', { name: 'Skip to content', exact: true });
      const box = page.getByRole('textbox', { name: 'Message your designer' });
      await box.fill('I need an FAQ assistant for my shop');
      if (way === 'keyboard') await box.press('Enter'); else await page.getByRole('button', { name: 'Send', exact: true }).click();
      await events.connected(1);
      host.run = runResult({ run_id: 'run-2', status: 'completed', output: 'All done.' });
      events.emit('run.completed', { generation: 1, segment_id: 's1' }, 1);
      await expect(page.getByText('All done.')).toBeVisible();
      await expect(box).toBeEnabled();
      await page.waitForTimeout(500);
      const active = await page.evaluate(() => document.activeElement?.className || document.activeElement?.tagName);
      expect(active, 'a finished run does not move focus to the link').not.toContain('shell-skip');
      expect(await clipped(page), 'and the link is hidden').toBe(true);
      await expect(skip).not.toBeFocused();
    } finally { await events.close(); }
  });
}

test('Tab from the page start still shows the skip link', async ({ page }) => {
  await mockHost(page);
  await page.goto('/');
  await page.keyboard.press('Tab');
  const skip = page.getByRole('link', { name: 'Skip to content', exact: true });
  await expect(skip).toBeFocused();
  expect(await clipped(page)).toBe(false);
  await expect(skip).toBeInViewport();
  expect((await skip.boundingBox())!.width).toBeGreaterThan(60);
});

test('a focus the script gives the link after a pointer press (not the keyboard) does not show it over the conversation', async ({ page }) => {
  await mockHost(page);
  await page.goto(`/workspaces/${WS}/agent/design`);
  const skip = page.getByRole('link', { name: 'Skip to content', exact: true });
  await page.getByRole('textbox', { name: 'Message your designer' }).click();            // the last thing the person did was a press
  await page.evaluate(() => document.querySelector<HTMLElement>('.shell-skip')!.focus());   // whatever moves focus to the page top
  await expect(skip).toBeFocused();
  expect(await clipped(page), 'focused by script, not shown').toBe(true);
});

// A full-page screenshot (a person's "save the whole page", a tester's capture) of a document that is scrolled paints a fixed element
// parked above the screen at the scroll offset instead, so a link hidden only by its position showed over the conversation
// ("Skip to content" over a message). Hidden by clipping, it paints nothing in any capture.
test('a full-page capture of a scrolled page paints no skip link', async ({ page }) => {
  await mockHost(page);
  await page.setViewportSize({ width: 1280, height: 900 });
  await page.goto(`/workspaces/${WS}/agent/design`);
  await expect(page.getByRole('textbox', { name: 'Message your designer' })).toBeVisible();
  await page.evaluate(() => { const tail = document.createElement('div'); tail.style.height = '600px'; document.body.appendChild(tail); window.scrollTo(0, 400); });
  const where = { x: 0, y: 400 - 80 - 10, width: 220, height: 70 };       // where a fixed `top: -5rem` lands in a capture of the whole page
  await page.waitForTimeout(300);
  const withLink = await page.screenshot({ fullPage: true, clip: where });
  await page.addStyleTag({ content: '.shell-skip { visibility: hidden !important; }' });
  const without = await page.screenshot({ fullPage: true, clip: where });
  expect(withLink.equals(without), 'the link paints nothing until it has keyboard focus').toBe(true);
});
