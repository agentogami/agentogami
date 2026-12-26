import { expect, test, type Page } from '@playwright/test';
import { mkdirSync } from 'node:fs';
import { join } from 'node:path';
import { BUILD_ROW, journeyHost, moveTo, WS, type JourneyState } from './journey-fixtures';

/** Look and motion corrections (2026-12): the seal plays where the person can see it, the phone's decision row leaves room for the
 * card, the Go live crane (Take flight) answers only a Go live that happens while the page is open, and the inbox marks a seal as seen when its row is
 * opened. Fixtures only: the host is answered at the network edge. SHOT_DIR says where the evidence pictures go. */
const design = `/workspaces/${WS}/agent/design`;
const shots = process.env.SHOT_DIR;
const picture = async (page: Page, name: string) => {
  if (!shots) return;
  mkdirSync(shots, { recursive: true });
  await page.screenshot({ path: join(shots, `${name}.png`) });
};

/** The journey's build approval with a long card, as a real one is (the plan, the assumptions, the limits). */
function tallBuild() {
  const row = structuredClone(BUILD_ROW);
  const body = JSON.parse(row.description);
  body.card.purpose = 'Answer return questions from the shop website and the return policy. '.repeat(6);
  body.card.assumed = Array.from({ length: 6 }, (_, index) => `The designer assumed rule number ${index + 1} of the shop. `.repeat(3));
  row.description = JSON.stringify(body);
  return row;
}
const seal = (page: Page) => page.locator('.approval-seal');
// a CSS transition still in flight is an animation too, without a name
const sealRuns = (page: Page) => page.evaluate(() => document.getAnimations().map(each => (each as CSSAnimation).animationName ?? '')
  .filter(name => name.startsWith('approval-seal')).sort());
const sealFlag = (page: Page, id: string) => page.evaluate(key => sessionStorage.getItem(key), `bm-reveal:seal:${id}`);

async function buildCard(page: Page, viewport: { width: number; height: number }) {
  await page.setViewportSize(viewport);
  const state = await journeyHost(page, 'build');
  state.approvals = [tallBuild()];
  await page.goto(design);
  await expect(page.getByRole('button', { name: 'Approve and build' })).toBeVisible({ timeout: 15_000 });
  return state;
}

for (const [width, height] of [[1440, 900], [390, 844]] as const) {
  test(`seal: the build card's envelope plays when it scrolls into view, not while it is far above the screen (${width} wide)`, async ({ page }) => {
    await buildCard(page, { width, height });
    await page.waitForTimeout(600);
    // the card brought its decision row into view, so the envelope at the card's top is above the screen
    const where = await seal(page).evaluate(node => node.getBoundingClientRect().bottom);
    expect(where, 'the envelope is above the screen').toBeLessThan(0);
    expect(await sealRuns(page), 'nothing plays where nobody sees it').toEqual([]);
    expect(await sealFlag(page, 'ap-1'), 'it is not marked as seen').toBeNull();
    await picture(page, `seal-offscreen-${width}`);
    // the person scrolls up to read the card: now it folds and seals, once
    await seal(page).evaluate(node => node.scrollIntoView({ block: 'center' }));
    await expect.poll(() => sealRuns(page)).toEqual(['approval-seal-flap', 'approval-seal-land']);
    expect(await sealFlag(page, 'ap-1')).toBe('1');
    await picture(page, `seal-in-view-${width}`);
  });
}

test('seal: under reduced motion the envelope is shown closed, whether or not it was ever in view', async ({ page }) => {
  await page.emulateMedia({ reducedMotion: 'reduce' });
  await buildCard(page, { width: 390, height: 844 });
  expect(await sealRuns(page)).toEqual([]);
  const closed = await page.evaluate(() => {
    const flap = getComputedStyle(document.querySelector('.approval-seal-flap')!), diamond = getComputedStyle(document.querySelector('.approval-seal-diamond')!);
    return { flap: flap.transform, diamond: diamond.opacity };
  });
  expect(closed).toEqual({ flap: 'none', diamond: '1' });
});

test('phone: the sticky decision row leaves most of the screen to the card, and the three decisions stay reachable', async ({ page }) => {
  await buildCard(page, { width: 390, height: 844 });
  await page.waitForTimeout(600);
  const row = await page.locator('.approval-decision').evaluate(node => {
    const box = node.getBoundingClientRect();
    const buttons = [...node.querySelectorAll('button')].map(each => { const r = each.getBoundingClientRect(); return { top: r.top, bottom: r.bottom, left: r.left, right: r.right }; });
    return { height: box.height, buttons, vh: innerHeight, vw: innerWidth };
  });
  expect(row.buttons).toHaveLength(3);
  for (const button of row.buttons) {
    expect(button.top).toBeGreaterThanOrEqual(0);
    expect(button.bottom).toBeLessThanOrEqual(row.vh);
    expect(button.left).toBeGreaterThanOrEqual(0);
    expect(button.right).toBeLessThanOrEqual(row.vw);
  }
  expect(row.height, `the row is ${Math.round(row.height)} px of ${row.vh}`).toBeLessThanOrEqual(row.vh * 0.14);
  await picture(page, 'build-card-390');
});

test('desktop: the build card keeps its one primary action', async ({ page }) => {
  await buildCard(page, { width: 1440, height: 900 });
  await page.waitForTimeout(600);
  await expect(page.locator('.approval-decision .ui-button--primary')).toHaveCount(1);
  await picture(page, 'build-card-1440');
});

/** Take flight (packages/brand/ORIGAMI.md): the one motion of the Go live card. The names of the animations that have not finished. */
const running = (page: Page) => page.evaluate(() => document.getAnimations().filter(each => each.playState !== 'finished')
  .map(each => (each as CSSAnimation).animationName ?? ''));
/** The crane is drawn above the page (on the body), so a scrolling panel cannot cut it off. */
const crane = (page: Page) => page.locator('.take-flight-crane');

test('take flight: opening a live agent plays nothing, even when its live read arrives late', async ({ page }) => {
  await page.setViewportSize({ width: 1440, height: 900 });
  const state = await journeyHost(page, 'live');
  moveTo(state, 'live');
  await page.route(url => url.pathname.endsWith('/designer/live'), async route => { await new Promise(done => setTimeout(done, 700)); await route.fallback(); });
  await page.goto(design);
  const card = page.getByRole('region', { name: 'Go live' });
  await expect(card).toHaveAttribute('data-state', 'live', { timeout: 15_000 });
  await page.waitForTimeout(500);
  await expect(card).not.toHaveAttribute('data-reveal');
  await expect(crane(page)).toHaveCount(0);
  expect((await running(page)).filter(name => name.startsWith('take-flight')), 'no crane flies').toEqual([]);
  await picture(page, 'golive-card-live-1440');
});

test('take flight: an agent that goes live while the page is open sends one crane off the live dot, in place of the glow', async ({ page }) => {
  await page.setViewportSize({ width: 1440, height: 900 });
  const state = await journeyHost(page, 'going-live');
  moveTo(state, 'going-live');
  await page.goto(design);
  const card = page.getByRole('region', { name: 'Go live' });
  await expect(card.getByRole('heading', { name: 'Version 1 is going live' })).toBeVisible({ timeout: 15_000 });
  await expect(card).not.toHaveAttribute('data-reveal');
  await expect(crane(page)).toHaveCount(0);
  // The test makes the step five times longer (1400 ms for 280 ms), so every check below lands inside the flight on a loaded machine too.
  await page.addStyleTag({ content: ':root { --dur-slow: 1400ms !important; }' });
  moveTo(state, 'live');
  await expect(card).toHaveAttribute('data-state', 'live', { timeout: 15_000 });
  await expect(card).toHaveAttribute('data-reveal', 'true');
  await expect(crane(page)).toHaveCount(1);
  await expect(crane(page)).toHaveAttribute('aria-hidden', 'true');
  // it starts on the live dot: its place before any movement is the dot's place on the screen
  const dot = (await card.locator('.live-dot').boundingBox())!;
  const from = await crane(page).evaluate(node => ({ left: parseFloat((node as HTMLElement).style.left), top: parseFloat((node as HTMLElement).style.top) }));
  expect(Math.abs(from.left + 10 - dot.x), 'the crane starts at the dot (across)').toBeLessThan(2);
  expect(Math.abs(from.top + 26 - (dot.y + dot.height)), 'the crane starts at the dot (down)').toBeLessThan(2);
  const flight = await page.evaluate(() => document.getAnimations().filter(each => ((each as CSSAnimation).animationName ?? '').startsWith('take-flight'))
    .map(each => ({ name: (each as CSSAnimation).animationName, loops: each.effect?.getComputedTiming().iterations, end: Number(each.effect?.getComputedTiming().endTime) })));
  expect(flight.map(each => each.name).sort(), 'the ring opens, the wing flaps, the crane flies').toEqual(['take-flight-flap', 'take-flight-fly', 'take-flight-ring']);
  expect(flight.every(each => Number.isFinite(each.loops)), 'no part of the flight loops').toBe(true);
  expect(Math.round(Math.max(...flight.map(each => each.end))), 'the whole flight is two steps of --dur-slow (560 ms in the product)').toBe(2800);
  expect(await running(page), 'the glow is gone').not.toContain('talk-card-reveal');
  // evidence only: three stills of the flight, held at their moment, then the flight goes on
  if (shots) for (const part of [0.1, 0.46, 0.8]) {
    await page.evaluate(share => document.getAnimations().filter(each => ((each as CSSAnimation).animationName ?? '') === 'take-flight-fly')
      .forEach(each => { each.pause(); each.currentTime = share * 2800; }), part);
    await picture(page, `take-flight-${Math.round(part * 100)}-1440`);
  }
  await page.evaluate(() => document.getAnimations().forEach(each => { if (each.playState === 'paused') each.play(); }));
  // when the flight ends the crane is taken away, the live line stands as before and the page has no sideways scroll
  await expect(crane(page), 'the crane has left').toHaveCount(0, { timeout: 6000 });
  expect((await running(page)).filter(name => name.startsWith('take-flight')), 'the flight has ended').toEqual([]);
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= document.documentElement.clientWidth), 'no sideways scroll').toBe(true);
  await expect(card.getByText('Version 1 is live')).toBeVisible();
  await picture(page, 'take-flight-end-1440');
});

test('take flight: in a right-to-left page the crane starts on the dot and is mirrored, so it flies toward the end of the line', async ({ page }) => {
  await page.setViewportSize({ width: 1440, height: 900 });
  await page.addInitScript(() => { try { localStorage.setItem('agentogami_studio_language', 'fa'); } catch { /* optional */ } });
  const state = await journeyHost(page, 'going-live');
  moveTo(state, 'going-live');
  await page.goto(design);
  const card = page.getByRole('region', { name: 'Go live' });
  await expect(card).toHaveAttribute('data-state', 'starting', { timeout: 15_000 });
  await expect(page.locator('html')).toHaveAttribute('dir', 'rtl');
  await page.addStyleTag({ content: ':root { --dur-slow: 1400ms !important; }' });
  moveTo(state, 'live');
  await expect(card).toHaveAttribute('data-reveal', 'true', { timeout: 15_000 });
  await expect(crane(page)).toHaveAttribute('data-rtl', 'true');
  const dot = (await card.locator('.live-dot').boundingBox())!;
  const left = await crane(page).evaluate(node => parseFloat((node as HTMLElement).style.left));
  expect(Math.abs(left + 20 - (dot.x + dot.width)), 'the crane starts at the dot').toBeLessThan(2);
  await picture(page, 'take-flight-rtl-1440');
});

test('take flight: with reduced motion nothing moves and no crane is drawn', async ({ page }) => {
  await page.emulateMedia({ reducedMotion: 'reduce' });
  await page.setViewportSize({ width: 390, height: 844 });
  const state = await journeyHost(page, 'going-live');
  moveTo(state, 'going-live');
  await page.goto(design);
  const card = page.getByRole('region', { name: 'Go live' });
  await expect(card.getByRole('heading', { name: 'Version 1 is going live' })).toBeVisible({ timeout: 15_000 });
  moveTo(state, 'live');
  await expect(card).toHaveAttribute('data-state', 'live', { timeout: 15_000 });
  await expect(card).toHaveAttribute('data-reveal', 'true');
  expect((await running(page)).filter(name => name.startsWith('take-flight') || name === 'talk-card-reveal'), 'nothing plays').toEqual([]);
  await expect(crane(page)).toHaveCount(0);
  await expect(card.locator('.take-flight-ring')).toBeHidden();
  await picture(page, 'take-flight-reduced-390');
});

/** The inbox with one build approval waiting (the journey host answers the inbox empty; this one row is added). */
async function inboxWith(page: Page, state: JourneyState) {
  const row = tallBuild();
  await page.route(url => url.pathname === '/api/inbox', route => route.fulfill({ json: { count: 1, approvals: [
    { agent_name: 'Returns helper', workspace_id: WS, approval: row }], questions: [], weekly_alerts: [], comments_to_review: [] } }));
  state.approvals = [row];
}

test('inbox on a phone: the seal is marked as seen when the row is opened, not while the list is showing', async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 844 });
  const state = await journeyHost(page, 'quiet');
  await inboxWith(page, state);
  await page.goto('/inbox');
  const row = page.getByRole('list', { name: 'Requests' }).getByRole('button').first();
  await expect(row).toBeVisible({ timeout: 15_000 });
  await page.waitForTimeout(500);
  expect(await sealFlag(page, 'ap-1'), 'the card is not on screen yet').toBeNull();
  await picture(page, 'inbox-list-390');
  // a reload before opening changes nothing
  await page.reload();
  await expect(row).toBeVisible({ timeout: 15_000 });
  await page.waitForTimeout(300);
  expect(await sealFlag(page, 'ap-1')).toBeNull();
  await row.click();
  await expect(page.getByRole('button', { name: 'Approve and build' })).toBeVisible();
  await seal(page).evaluate(node => node.scrollIntoView({ block: 'center' }));
  await expect.poll(() => sealRuns(page)).toEqual(['approval-seal-flap', 'approval-seal-land']);
  expect(await sealFlag(page, 'ap-1')).toBe('1');
  await picture(page, 'inbox-row-open-390');
});
