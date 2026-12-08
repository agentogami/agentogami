import { expect, test, type Locator } from '@playwright/test';

// T05.57b: the designer's question card and the blueprint's summaries, with Persian text, in a right-to-left page at
// phone width: no sideways scroll, each paragraph reads in its own direction, mixed English stays in order, both themes.
const themes = ['light', 'dark'] as const;

/** Where the first line of text sits inside its box: the gap to the left edge and to the right edge. */
async function gaps(element: Locator) {
  return element.evaluate(node => {
    const range = document.createRange();
    range.selectNodeContents(node);
    const text = range.getBoundingClientRect();
    const box = node.getBoundingClientRect();
    return { left: text.left - box.left, right: box.right - text.right };
  });
}

for (const theme of themes) {
  test(`T05.57b question card and blueprint summaries in Persian at phone width (${theme})`, async ({ page }, info) => {
    const errors: string[] = [];
    page.on('pageerror', error => errors.push(error.message));
    await page.setViewportSize({ width: 390, height: 844 });
    await page.addInitScript(value => localStorage.setItem('agentogami_theme', value), theme);
    await page.emulateMedia({ colorScheme: theme });
    await page.goto('/e2e/rtl-cards.html');
    const card = page.getByLabel('Questions from your agent');
    await expect(card).toBeVisible();
    // The question: Persian with an English word in it, laid out right to left.
    const question = card.locator('legend p').first();
    await expect(question).toContainText('Shopify');
    const q = await gaps(question);
    expect(q.right, 'a Persian paragraph sits at the right edge').toBeLessThan(q.left);
    // An English question in the same right-to-left card reads left to right, from the left edge.
    const english_q = await gaps(card.locator('legend p').nth(1));
    expect(english_q.left, 'an English paragraph sits at the left edge').toBeLessThan(english_q.right);
    // Choices: each button takes its direction from its own text.
    const choices = card.locator('.question-choices button');
    const directions = await choices.evaluateAll(nodes => nodes.map(node => getComputedStyle(node).direction));
    expect(directions).toEqual(['rtl', 'rtl', 'ltr', 'ltr', 'rtl']);
    // The blueprint: Persian summaries read right to left, an English one left to right.
    const purpose = page.getByLabel('Purpose tile').locator('> p');
    const persian = await gaps(purpose);
    expect(persian.right).toBeLessThan(persian.left);
    const english = await gaps(page.locator('.blueprint-stages li').nth(1).locator('span').nth(1));
    expect(english.left, 'an English line in the same page starts at the left edge').toBeLessThan(english.right);
    const englishTile = await gaps(page.getByLabel('Model tile').locator('> p'));
    expect(englishTile.left, 'an English tile summary starts at the left edge').toBeLessThan(englishTile.right);
    const missing = page.getByLabel("What's missing").locator('li');
    await expect(missing).toHaveCount(2);
    // Phone width: one column of tiles, nothing scrolls sideways, nothing overflows its card.
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), 'sideways scroll').toBe(true);
    const tiles = await page.locator('.blueprint-tile').evaluateAll(nodes => nodes.map(node => node.getBoundingClientRect()));
    expect(new Set(tiles.map(box => Math.round(box.left))).size, 'one column').toBe(1);
    for (const box of tiles) expect(box.right).toBeLessThanOrEqual(390 + 0.5);
    // The state chip sits at the end edge of its tile (the left, in this layout).
    const summary = page.getByLabel('Knowledge tile').locator('summary');
    const stateName = summary.locator('.blueprint-state-name');
    const [sBox, nBox] = await Promise.all([summary.boundingBox(), stateName.boundingBox()]);
    expect(nBox!.x - sBox!.x).toBeLessThan(sBox!.x + sBox!.width - (nBox!.x + nBox!.width));
    await page.screenshot({ path: info.outputPath(`cards-persian-${theme}.png`), fullPage: true });
    expect(errors).toEqual([]);
  });
}
