import { expect, test, type Page } from '@playwright/test';
import { mkdtempSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { visibleTextProblems } from '../src/components/ui/plain-words.mjs';

// T05.53 / T05.57: the delivered chat page and the embeddable widget, against the real host (tests_e2e/
// test_chat_delivery_browser.py starts it and a worker with a scripted model). The page follows the walk test's rules
// (T05.22): both themes, desktop and phone width, plain words, no raw identifier, no sideways scroll, no page error.
// The widget runs on a page of an allowed site (a routed https origin), with and without a signed identity.
const env = (name: string) => process.env[name]!;
const site = env('CHAT_E2E_SITE');
const evil = env('CHAT_E2E_EVIL');
const apiBase = env('CHAT_E2E_API');
const identity = JSON.parse(env('CHAT_E2E_IDENTITY')) as { userId: string; ts: number; hmac: string };
const forged = JSON.parse(env('CHAT_E2E_FORGED')) as { userId: string; ts: number; hmac: string };
const wrongDate = 'It gave me the wrong date.';
const pair = JSON.parse(env('CHAT_E2E_PAIR')) as { userId: string; ts: number; hmac: string }[];
const idShapes = [/\bws_[0-9a-f]{8,}\b/i, /\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b/i,
  /\brun_[0-9a-f]{16,}\b/i, /\bwst1\./];
const viewports = [['desktop', { width: 1280, height: 800 }], ['phone', { width: 390, height: 844 }]] as const;
const themes = ['light', 'dark'] as const;
const persian = 'سفارش من کجاست؟ ORD-123';

let widgetFile = '';
test.beforeAll(async () => {
  // The widget is its own bundle; build it where this run can serve it.
  const out = mkdtempSync(join(tmpdir(), 'b0553-widget-'));
  process.env.AGENTOGAMI_WIDGET_OUT = out;
  const { build } = await import('vite');
  await build({ configFile: 'vite.widget.config.ts', logLevel: 'error' });
  widgetFile = join(out, 'widget.js');
});

async function noSideways(page: Page, what: string) {
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), `${what} scrolls sideways`).toBe(true);
}

async function ask(page: Page, text: string) {
  await page.getByRole('textbox').fill(text);
  await page.getByRole('button', { name: /^(Send|ارسال)$/ }).click();
}

for (const [width, size] of viewports) {
  for (const theme of themes) {
    test(`T05.53 chat page: ask and read an answer (${width}, ${theme})`, async ({ page }, info) => {
      const errors: string[] = [];
      page.on('pageerror', error => errors.push(error.message));
      await page.addInitScript(value => localStorage.setItem('agentogami_theme', value), theme);
      await page.emulateMedia({ colorScheme: theme });
      await page.setViewportSize(size);
      await page.goto('/chat.html');
      await expect(page.locator('main#main-content')).toBeVisible();
      await expect(page.locator('main [aria-busy="true"], main .ui-loader')).toHaveCount(0, { timeout: 15_000 });
      await expect(page.locator('html')).toHaveAttribute('data-theme', theme);
      await expect(page.getByRole('heading', { level: 1 })).toHaveText('Orders helper');
      await ask(page, 'Where is my order?');
      const log = page.getByRole('log');
      await expect(log).toContainText('Your order ORD-123 has shipped', { timeout: 20_000 });
      await expect(log.locator('strong')).toHaveText('ORD-123');
      await expect(page.getByRole('button', { name: 'Send' })).toBeDisabled();
      const text = await page.locator('body').innerText();
      expect(visibleTextProblems(text, []), `${width} ${theme}`).toEqual([]);
      for (const shape of idShapes) expect(text, `${width} ${theme} shows an identifier`).not.toMatch(shape);
      if (width === 'phone') await noSideways(page, 'chat page');
      await page.screenshot({ path: info.outputPath(`chat-${width}-${theme}.png`), fullPage: true });
      expect(errors).toEqual([]);
    });
  }
}

test('T05.53 chat page: a refused site sees a plain unavailable note, not a broken page', async ({ page }) => {
  await page.route('**/widget/v1/config', route => route.fulfill({ status: 503, json: { detail: 'unavailable' } }));
  await page.goto('/chat.html');
  await expect(page.getByRole('alert')).toHaveText('Chat is not available right now.');
});

test.describe('T05.57a Persian', () => {
  test.use({ locale: 'fa-IR' });

  test('the page lays out right to left and each message takes its direction from its text', async ({ page }, info) => {
    await page.setViewportSize({ width: 390, height: 844 });
    await page.goto('/chat.html');
    const surface = page.locator('section.chat-surface');
    await expect(surface).toHaveAttribute('dir', 'rtl');
    await expect(surface).toHaveAttribute('lang', 'fa');
    await expect(page.locator('html')).toHaveAttribute('dir', 'rtl');
    await expect(page.getByRole('button', { name: 'ارسال' })).toBeVisible();
    await expect(page.getByRole('textbox')).toHaveAttribute('dir', 'auto');
    await ask(page, persian);
    const log = page.getByRole('log');
    await expect(log).toContainText('ORD-123 ارسال شد', { timeout: 20_000 });
    // The same page reads English too, and each bubble resolves its own direction from its text.
    await ask(page, 'Where is my order?');
    await expect(log).toContainText('Your order ORD-123 has shipped', { timeout: 20_000 });
    const directions = await page.locator('.chat-bubble').evaluateAll(nodes => nodes.map(node => getComputedStyle(node).direction));
    expect(directions).toEqual(['rtl', 'rtl', 'ltr', 'ltr']);
    // The page is mirrored: the visitor's own bubble sits at the end edge, the left of a right-to-left page, and the
    // agent's at the start edge, the right.
    const mine = await page.locator('.chat-turn--you .chat-bubble').first().boundingBox();
    const theirs = await page.locator('.chat-turn--agent .chat-bubble').first().boundingBox();
    expect(mine!.x + mine!.width / 2).toBeLessThan(390 / 2);
    expect(theirs!.x + theirs!.width / 2).toBeGreaterThan(390 / 2);
    await noSideways(page, 'Persian chat page');
    const text = await page.locator('body').innerText();
    expect(text).toContain('ORD-123');
    await page.screenshot({ path: info.outputPath('chat-persian-phone.png'), fullPage: true });
  });

  test('an explicit left-to-right setting wins over the visitor language', async ({ page }) => {
    await page.route('**/widget/v1/config', async route => {
      const response = await route.fetch();
      await route.fulfill({ response, json: { ...(await response.json()), language: 'en', direction: 'ltr' } });
    });
    await page.goto('/chat.html');
    await expect(page.locator('section.chat-surface')).toHaveAttribute('dir', 'ltr');
    await expect(page.getByRole('button', { name: 'Send' })).toBeVisible();
  });
});

async function embed(page: Page, origin: string, attributes: string) {
  // The embedding site is a routed https origin; the widget script is the bundle built above; every other request goes out.
  await page.route(`${origin}/**`, route => route.fulfill({ contentType: 'text/html', body:
    `<!doctype html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1"><title>Shop</title></head>
<body><h1 id="shop-title">The shop</h1><p>Welcome to the shop.</p>
<script src="${apiBase}/widget.js" data-key="${env('CHAT_E2E_KEY')}" data-host="${apiBase}" ${attributes} async></script></body></html>` }));
  await page.route(`${apiBase}/widget.js`, route => route.fulfill({ path: widgetFile, contentType: 'text/javascript' }));
  await page.goto(`${origin}/`);
}

for (const [width, size] of viewports) {
  test(`T05.53 widget: opens on an allowed site and answers (${width})`, async ({ page }, info) => {
    const errors: string[] = [];
    page.on('pageerror', error => errors.push(error.message));
    await page.setViewportSize(size);
    await embed(page, site, '');
    const titleSize = await page.locator('#shop-title').evaluate(node => getComputedStyle(node).fontSize);
    await page.getByRole('button', { name: 'Chat with us' }).click();
    await ask(page, 'Where is my order?');
    await expect(page.getByRole('log')).toContainText('Your order ORD-123 has shipped', { timeout: 20_000 });
    // The widget draws in a shadow root: the site's own page is untouched.
    expect(await page.locator('#shop-title').evaluate(node => getComputedStyle(node).fontSize)).toBe(titleSize);
    await noSideways(page, 'site with widget');
    await page.screenshot({ path: info.outputPath(`widget-${width}.png`) });
    expect(errors).toEqual([]);
  });
}

test.describe('T05.57a Persian widget', () => {
  test.use({ locale: 'fa-IR' });
  test('the widget is right to left and keeps mixed text readable', async ({ page }, info) => {
    await page.setViewportSize({ width: 390, height: 844 });
    await embed(page, site, '');
    await page.getByRole('button', { name: 'گفتگو با ما' }).click();
    await expect(page.locator('section.chat-surface')).toHaveAttribute('dir', 'rtl');
    await ask(page, persian);
    await expect(page.getByRole('log')).toContainText('ORD-123 ارسال شد', { timeout: 20_000 });
    const direction = await page.locator('.chat-turn--agent .chat-bubble').evaluate(node => getComputedStyle(node).direction);
    expect(direction).toBe('rtl');
    await noSideways(page, 'Persian widget');
    await page.screenshot({ path: info.outputPath('widget-persian-phone.png') });
  });
});

test('T05.53b widget: a signed user is recognised by the host', async ({ page }) => {
  await embed(page, site, `data-user-id="${identity.userId}" data-user-ts="${identity.ts}" data-user-hmac="${identity.hmac}"`);
  await page.getByRole('button', { name: 'Chat with us' }).click();
  await ask(page, 'Where is my order?');
  await expect(page.getByRole('log')).toContainText('Your order ORD-123 has shipped', { timeout: 20_000 });
});

test('T05.53b widget: a forged signature gets no chat', async ({ page }) => {
  await embed(page, site, `data-user-id="${forged.userId}" data-user-ts="${forged.ts}" data-user-hmac="${forged.hmac}"`);
  await page.getByRole('button', { name: 'Chat with us' }).click();
  await ask(page, 'Where is my order?');
  await expect(page.getByRole('alert')).toHaveText('Chat is not available right now.');
  await expect(page.getByRole('log')).not.toContainText('has shipped');
});

test('T05.53b widget: a site that is not allowed sees no widget at all', async ({ page }) => {
  // The host answers its public settings without CORS headers to a site that is not allowed, so the browser refuses
  // them and the widget stays hidden.
  const refused = page.waitForEvent('requestfailed', request => request.url().endsWith('/widget/v1/config'));
  await embed(page, evil, '');
  await refused;
  await expect(page.getByRole('button', { name: 'Chat with us' })).toHaveCount(0);
  await expect(page.locator('#shop-title')).toBeVisible();
});

test('F1 one tab, two people: the second signed user gets a fresh session and an empty log, and so does an anonymous one', async ({ page }) => {
  const [first, second] = pair;
  const as = (who: { userId: string; ts: number; hmac: string }) => `data-user-id="${who.userId}" data-user-ts="${who.ts}" data-user-hmac="${who.hmac}"`;
  await embed(page, site, as(first));
  await page.getByRole('button', { name: 'Chat with us' }).click();
  await ask(page, 'Where is my order?');
  await expect(page.getByRole('log')).toContainText('Your order ORD-123 has shipped', { timeout: 20_000 });
  const keptForFirst = await page.evaluate(() => Object.keys(sessionStorage).filter(name => name.startsWith('agentogami_chat')));
  expect(keptForFirst.length, 'the first user left a token and a transcript').toBeGreaterThanOrEqual(2);
  expect(keptForFirst.every(name => name.endsWith(`:u:${first.userId}`))).toBe(true);
  // The same tab, the same site origin, another signed-in person.
  await page.unrouteAll({ behavior: 'ignoreErrors' });
  await embed(page, site, as(second));
  await page.getByRole('button', { name: 'Chat with us' }).click();
  await expect(page.getByText('Ask a question to get started.')).toBeVisible();
  await expect(page.getByRole('log')).not.toContainText('has shipped');
  const afterSwitch = await page.evaluate(() => Object.keys(sessionStorage).filter(name => name.startsWith('agentogami_chat')));
  expect(afterSwitch.some(name => name.endsWith(`:u:${first.userId}`)), 'the first user\'s entries are removed').toBe(false);
  await ask(page, 'Where is my order?');
  await expect(page.getByRole('log')).toContainText('Your order ORD-123 has shipped', { timeout: 20_000 });
  // And a visitor who is not signed in meets neither.
  await page.unrouteAll({ behavior: 'ignoreErrors' });
  await embed(page, site, '');
  await page.getByRole('button', { name: 'Chat with us' }).click();
  await expect(page.getByText('Ask a question to get started.')).toBeVisible();
  await expect(page.getByRole('log')).not.toContainText('has shipped');
});

test('T05.55 chat page: thumbs, a comment on a thumbs-down, and the on-by-default notice', async ({ page }, info) => {
  await page.setViewportSize({ width: 390, height: 844 });
  await page.goto('/chat.html');
  await expect(page.getByText('Your ratings and comments are shared with the team that runs this assistant.')).toBeVisible();
  await ask(page, 'Where is my order?');
  await expect(page.getByRole('log')).toContainText('Your order ORD-123 has shipped', { timeout: 20_000 });
  const rating = page.getByRole('group', { name: 'Rate this answer' });
  await expect(rating).toBeVisible();
  await rating.getByRole('button', { name: /Not helpful/ }).click();
  await page.getByLabel('What went wrong? (optional)').fill(wrongDate);
  await page.getByRole('button', { name: 'Send comment' }).click();
  await expect(page.getByText('Thank you for your feedback.')).toBeVisible();
  await expect(rating).toHaveCount(0);
  const text = await page.locator('body').innerText();
  expect(visibleTextProblems(text, [])).toEqual([]);
  await noSideways(page, 'chat page with feedback');
  await page.screenshot({ path: info.outputPath('chat-feedback-phone.png'), fullPage: true });
  // The rating survives a reload (kept for this tab only), so a rated answer is not offered again.
  await page.reload();
  await expect(page.getByRole('log')).toContainText('has shipped');
  await expect(page.getByRole('group', { name: 'Rate this answer' })).toHaveCount(0);
});

test('T05.55 a thumbs-up needs no comment, and a skipped comment still keeps the thumbs-down', async ({ page }) => {
  await page.goto('/chat.html');
  await ask(page, 'Where is my order?');
  await expect(page.getByRole('log')).toContainText('has shipped', { timeout: 20_000 });
  await page.getByRole('button', { name: /^👍 Helpful$|Helpful/ }).first().click();
  await expect(page.getByText('Thank you for your feedback.')).toBeVisible();
  await ask(page, 'And my other order?');
  await expect(page.getByRole('log')).toContainText('has shipped', { timeout: 20_000 });
  await page.getByRole('button', { name: /Not helpful/ }).click();
  await page.getByRole('button', { name: 'No comment' }).click();
  await expect(page.getByText('Thank you for your feedback.')).toHaveCount(2);
});

test(' under the newest answer the visitor is asked once "Did you get your answer?", and the host keeps the yes', async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 844 });
  await page.goto('/chat.html');
  await ask(page, 'Where is my order?');
  await expect(page.getByRole('log')).toContainText('has shipped', { timeout: 20_000 });
  const checkin = page.getByRole('group', { name: 'Did you get your answer?' });
  await expect(checkin).toHaveCount(1);
  const stored = page.waitForResponse(response => response.url().includes('/checkin') && response.request().method() === 'POST');
  await checkin.getByRole('button', { name: 'Yes', exact: true }).click();
  expect((await stored).status()).toBe(201);
  await expect(page.getByText('Thank you. The team sees your answer.')).toBeVisible();
  await expect(checkin).toHaveCount(0);
  await ask(page, 'And my other order?');
  await expect(page.getByRole('log')).toContainText('has shipped', { timeout: 20_000 });
  await expect(page.getByRole('group', { name: 'Did you get your answer?' }), 'asked under the newest answer only').toHaveCount(1);
  await noSideways(page, 'chat page with the check-in');
});

test('T05.55 when the client has switched feedback off the page shows no thumbs and no notice', async ({ page }) => {
  await page.route('**/widget/v1/config', async route => {
    const response = await route.fetch();
    await route.fulfill({ response, json: { ...(await response.json()), feedback: false } });
  });
  await page.goto('/chat.html');
  await ask(page, 'Where is my order?');
  await expect(page.getByRole('log')).toContainText('has shipped', { timeout: 20_000 });
  await expect(page.getByRole('group', { name: 'Rate this answer' })).toHaveCount(0);
  await expect(page.getByText(/ratings and comments are shared/)).toHaveCount(0);
});

test.describe('T05.55 Persian', () => {
  test.use({ locale: 'fa-IR' });
  test('thumbs, notice and comment box are Persian and lay out right to left', async ({ page }, info) => {
    await page.setViewportSize({ width: 390, height: 844 });
    await page.goto('/chat.html');
    await expect(page.getByText('امتیازها و نظرهای شما')).toBeVisible();
    await ask(page, persian);
    await expect(page.getByRole('log')).toContainText('ORD-123 ارسال شد', { timeout: 20_000 });
    await page.getByRole('button', { name: /مفید نبود/ }).click();
    await expect(page.getByLabel('چه مشکلی بود؟ (اختیاری)')).toBeVisible();
    await noSideways(page, 'Persian feedback');
    await page.screenshot({ path: info.outputPath('chat-feedback-persian.png'), fullPage: true });
    await page.getByRole('button', { name: 'بدون نظر' }).click();
    await expect(page.getByText('از بازخورد شما سپاسگزاریم.')).toBeVisible();
  });
});

test('T05.55 the widget carries the same thumbs, and a flag is never offered', async ({ page }) => {
  await embed(page, site, '');
  await page.getByRole('button', { name: 'Chat with us' }).click();
  await ask(page, 'Where is my order?');
  await expect(page.getByRole('log')).toContainText('has shipped', { timeout: 20_000 });
  await page.getByRole('button', { name: /Helpful/ }).first().click();
  await expect(page.getByText('Thank you for your feedback.')).toBeVisible();
  await expect(page.getByRole('button', { name: /flag/i })).toHaveCount(0);
});

test('N3 a signed user named anon and an anonymous visitor never share a tab\'s storage', async ({ page }) => {
  const named = pair[2];
  expect(named.userId).toBe('anon');
  await embed(page, site, `data-user-id="${named.userId}" data-user-ts="${named.ts}" data-user-hmac="${named.hmac}"`);
  await page.getByRole('button', { name: 'Chat with us' }).click();
  await ask(page, 'Where is my order?');
  await expect(page.getByRole('log')).toContainText('has shipped', { timeout: 20_000 });
  expect((await page.evaluate(() => Object.keys(sessionStorage))).every(name => !name.endsWith(':anon') || name.endsWith(':u:anon'))).toBe(true);
  await page.unrouteAll({ behavior: 'ignoreErrors' });
  await embed(page, site, '');
  await page.getByRole('button', { name: 'Chat with us' }).click();
  await expect(page.getByText('Ask a question to get started.')).toBeVisible();
  await expect(page.getByRole('log')).not.toContainText('has shipped');
});

// Issue #101 / the real frames reach the real page. The scripted model writes a note and calls a tool, then, after the
// tool's result, a long answer in small chunks (tests_e2e/test_chat_delivery_browser.py:STREAM). The page records every text the
// agent's bubble ever shows (a MutationObserver, installed before the page loads) and the raw bytes of the run's event stream (the
// page's own `fetch` is tapped), so the assertions read what the page really did, not what we assume.
const streamScripts = JSON.parse(env('CHAT_E2E_STREAM')) as Record<string, { note: string; answer: string }>;
const argumentText = env('CHAT_E2E_ARGUMENT');
const forbidden = [argumentText, 'word_count', 'text.word_count', 'tool_args', 'toolu_'];
const squash = (text: string) => text.replace(/\s+/g, ' ').trim();

async function watchTheBubble(page: Page) {
  await page.addInitScript(forbiddenTokens => {
    const w = window as unknown as { __bubbles: string[]; __leaks: string[]; __frames: string };
    w.__bubbles = []; w.__leaks = []; w.__frames = '';
    const realFetch = window.fetch.bind(window);
    window.fetch = async (...args: Parameters<typeof fetch>) => {
      const response = await realFetch(...args);
      const url = args[0] instanceof Request ? args[0].url : String(args[0]);
      if (/\/events(\?|$)/.test(url) && response.body) {
        const tap = response.clone().body!.getReader();
        const decoder = new TextDecoder();
        void (async () => { for (;;) { const { done, value } = await tap.read(); if (done) break; w.__frames += decoder.decode(value, { stream: true }); } })().catch(() => undefined);
      }
      return response;
    };
    let last = '';
    const look = () => {
      const bubbles = [...document.querySelectorAll('.chat-turn--agent .chat-bubble')].map(node => node.textContent ?? '');
      const shown = bubbles.join('\n');
      if (shown !== last) { last = shown; w.__bubbles.push(shown); }
      const everything = document.body?.textContent ?? '';
      for (const token of forbiddenTokens) if (everything.includes(token)) w.__leaks.push(token);
    };
    new MutationObserver(look).observe(document, { subtree: true, childList: true, characterData: true, attributes: true });
  }, forbidden);
}

async function recorded(page: Page) {
  return page.evaluate(() => {
    const w = window as unknown as { __bubbles: string[]; __leaks: string[]; __frames: string };
    return { bubbles: [...w.__bubbles], leaks: [...w.__leaks], frames: w.__frames };
  });
}

async function streamJourney(page: Page, marker: string, question: string, note: { marker: string; long: boolean }, endMarker: string, info: { annotations: { type: string; description?: string }[] }) {
  const script = streamScripts[marker];
  await watchTheBubble(page);
  await page.goto('/chat.html');
  await expect(page.locator('main [aria-busy="true"], main .ui-loader')).toHaveCount(0, { timeout: 15_000 });
  await ask(page, question);
  const log = page.getByRole('log');
  await expect(log).toContainText(endMarker, { timeout: 30_000 });
  await expect(page.locator('.chat-turn--agent .chat-bubble[aria-busy="true"]')).toHaveCount(0, { timeout: 15_000 });
  const seen = await recorded(page);
  const frameNames = [...seen.frames.matchAll(/^event: (\S+)$/gm)].map(match => match[1]);
  const count = (name: string) => frameNames.filter(frame => frame === name).length;
  info.annotations.push({ type: 'observer', description: `${marker}: ${seen.bubbles.length} bubble states, ${count('answer')} answer frames, ${count('retract')} retract frames; frames ${[...new Set(frameNames)].join(',')}` });
  const shortened = (text: string) => text.length > 60 ? `${text.slice(0, 40)}...(${text.length} chars)...${text.slice(-14)}` : text;
  const answerStart = squash(script.answer).slice(0, 20);
  console.log(`OBSERVER ${marker}: ${seen.bubbles.length} bubble states, frames: ${[...new Set(frameNames)].map(name => `${name} x${count(name)}`).join(', ')}\n` +
    seen.bubbles.map((text, index) => [index, text] as const).filter(([, text]) => !text.includes(answerStart) || text.includes(endMarker))
      .map(([index, text]) => `  state ${index}: ${JSON.stringify(shortened(text))}`).join('\n'));
  // The raw stream the page really received carried answer frames: if not, the host did not stream, and nothing below proves anything.
  expect(count('answer'), `no \`event: answer\` frame reached the page; it saw: ${JSON.stringify(seen.frames.slice(0, 600))}`).toBeGreaterThan(0);
  // The answer: whole, as saved, in the final bubble.
  const finalBubble = squash(await page.locator('.chat-turn--agent .chat-bubble').last().innerText());
  expect(finalBubble, 'the final answer is shown whole').toContain(squash(script.answer.replace(/\s*$/, '')).slice(0, 80));
  expect(finalBubble.endsWith(endMarker), 'the final answer ends where the model ended').toBe(true);
  expect(finalBubble.length, 'the final bubble holds the answer and nothing else').toBeLessThan(squash(script.answer).length + 20);
  expect(finalBubble, 'the note is not in the final text').not.toContain(note.marker);
  // The answer's words were visible while it was written: some state shows its start but not its end.
  const start = squash(script.answer).slice(0, 20);
  expect(seen.bubbles.some(text => text.includes(start) && !text.includes(endMarker)), 'the answer was shown before it was finished').toBe(true);
  // The note: a short one never appears; a long one may, and is gone before the answer (or any of its words) is shown.
  const withNote = seen.bubbles.filter(text => text.includes(note.marker));
  if (!note.long) {
    expect(withNote, 'a note under the hold was shown').toEqual([]);
    expect(seen.frames, 'a note under the hold left the server').not.toContain(note.marker);
    expect(count('retract'), 'nothing was retracted: nothing had left').toBe(0);
  } else {
    expect(count('retract'), 'a long note that left is withdrawn once').toBe(1);
    expect(seen.frames, 'the long note left the server in an answer frame, as designed').toContain(note.marker);
    expect(seen.bubbles.filter(text => text.includes(note.marker) && text.includes(start)), 'the note and the answer were never shown together').toEqual([]);
    const firstAnswerWord = seen.bubbles.findIndex(text => text.includes(start));
    expect(seen.bubbles.slice(firstAnswerWord).filter(text => text.includes(note.marker)), 'the note was gone when the answer began').toEqual([]);
    info.annotations.push({ type: 'observer', description: `${marker}: the long note was ${withNote.length > 0 ? `shown in ${withNote.length} states` : 'never rendered'}` });
  }
  // No tool name or argument at any moment: not in the page, not in a stream byte.
  expect(seen.leaks, 'a tool name or argument was on the page').toEqual([]);
  for (const token of forbidden) expect(seen.frames, `the stream carried ${token}`).not.toContain(token);
  expect(await page.locator('body').innerText()).not.toContain(argumentText);
  return seen;
}

test(' real host: a note under the hold is never shown, the answer streams in and stays whole', async ({ page }, info) => {
  const errors: string[] = [];
  page.on('pageerror', error => errors.push(error.message));
  await streamJourney(page, 'zq-short', 'Where is my order? zq-short', { marker: 'NOTE-SHORT-777', long: false }, 'ANSWER-END-EN', info);
  expect(errors).toEqual([]);
});

test(' real host: a note over the hold is withdrawn before the answer and is not in the final text', async ({ page }, info) => {
  const errors: string[] = [];
  page.on('pageerror', error => errors.push(error.message));
  await streamJourney(page, 'zq-long', 'Where is my order? zq-long', { marker: 'NOTE-LONG-888', long: true }, 'ANSWER-END-EN', info);
  expect(errors).toEqual([]);
});

test.describe(' real host, Persian', () => {
  test.use({ locale: 'fa-IR' });
  test('a Persian note under the hold is never shown and the Persian answer streams in', async ({ page }, info) => {
    await streamJourney(page, 'zq-fa', 'سفارش من کجاست؟ zq-fa', { marker: 'NOTE-SHORT-FA', long: false }, 'ANSWER-END-FA', info);
  });
});

// the owner's chat with agent-aqt4aa, 2026-11-08 (tests_e2e/test_chat_delivery_browser.py:IDENTITY_*). A question card is
// read as its text, never its JSON; a reply that claims to be Claude Code is refused by the kernel and asked again, and at no moment
// does the page show it, although it is longer than the stream's hold.
test(' real host: a question card reads as text and the gateway identity never reaches the page', async ({ page }, info) => {
  const errors: string[] = [];
  page.on('pageerror', error => errors.push(error.message));
  await watchTheBubble(page);
  await page.goto('/chat.html');
  await expect(page.locator('main [aria-busy="true"], main .ui-loader')).toHaveCount(0, { timeout: 15_000 });
  const log = page.getByRole('log');
  await ask(page, 'Research zq-card');
  await expect(log).toContainText('CARD-QUESTION-530', { timeout: 30_000 });
  await expect(page.locator('.chat-turn--agent .chat-bubble[aria-busy="true"]')).toHaveCount(0, { timeout: 15_000 });
  const card = squash(await page.locator('.chat-turn--agent .chat-bubble').last().innerText());
  expect(card, 'the card is its text, not its JSON').not.toContain('{');
  expect(card).not.toContain('"questions"');
  expect(card).toContain('South Korea support programs CARD-CHOICE-ONE');
  await expect(page.locator('.chat-turn--agent .chat-bubble').last().locator('li')).toHaveCount(2);
  await page.screenshot({ path: info.outputPath('d530-card.png'), fullPage: true });
  await ask(page, 'South Korea report zq-leak');
  await expect(log).toContainText('ANSWER-END-530', { timeout: 30_000 });
  await expect(page.locator('.chat-turn--agent .chat-bubble[aria-busy="true"]')).toHaveCount(0, { timeout: 15_000 });
  await page.screenshot({ path: info.outputPath('d530-answer.png'), fullPage: true });
  const seen = await recorded(page);
  const frameNames = [...seen.frames.matchAll(/^event: (\S+)$/gm)].map(match => match[1]);
  console.log(`OBSERVER d530: ${seen.bubbles.length} bubble states; frames ${[...new Set(frameNames)].map(name => `${name} x${frameNames.filter(f => f === name).length}`).join(', ')}; ` +
    `states with "Claude Code": ${seen.bubbles.filter(text => text.includes('Claude Code')).length}; stream bytes with it: ${seen.frames.includes('Claude Code')}`);
  expect(seen.bubbles.filter(text => text.includes('Claude Code')), 'the gateway identity was on the page at some moment').toEqual([]);
  expect(seen.frames, 'the gateway identity left the server in a stream frame').not.toContain('Claude Code');
  const finalBubble = squash(await page.locator('.chat-turn--agent .chat-bubble').last().innerText());
  expect(finalBubble.endsWith('ANSWER-END-530')).toBe(true);
  expect(await page.locator('body').innerText()).not.toContain('Claude Code');
  expect(errors).toEqual([]);
});
