import { expect, test } from '@playwright/test';
import type { Locator, Page } from '@playwright/test';
import { shot, shotOf } from './e2e-b-lib';
import { viewStorageKey } from '../src/store/viewKey';
import { SITE, bigSection, choiceOf, page as pageOf } from './page-choice-fixtures';
import type { FixtureChoice } from './page-choice-fixtures';

// 05.59 page choice: the card the client ticks on, under the brain's message. These specs mount the card on its own
// (designer-cards.html?card=pagechoice) and in the Studio, with the host mocked at the network edge. The selection is the client's own
// click: no request is made before it (the "nothing is read" rule).

const INDEX = 'client-knowledge';
const viewAs = (page: Page, mode: 'simple' | 'advanced') => page.addInitScript(([key, value]) => { if (!localStorage.getItem(key)) localStorage.setItem(key, value); }, [viewStorageKey(''), mode]);
const job = (over: Record<string, unknown> = {}) => ({ job_id: 'b'.repeat(32), index_name: INDEX, run_id: 'run-2', state: 'selected',
  pages_read: 0, pages_skipped: [], chunks: 0, cost: { amount: 0, currency: 'USD', usage_complete: false }, ...over });

type Requests = { selections: Record<string, unknown>[]; other: string[]; jobs: unknown[] };

/** The host at the network edge: the knowledge read (with jobs a test may change), the selection post, and a record of anything else. */
async function host(page: Page): Promise<Requests> {
  const state: Requests = { selections: [], other: [], jobs: [] };
  await page.route('**/api/workspaces/ws1/events**', route => route.abort());
  await page.route('**/api/workspaces/ws1/designer/knowledge', route => route.fulfill({ json: { workspace_id: 'ws1', index: INDEX, available: true, jobs: state.jobs, sources: [] } }));
  await page.route('**/api/knowledge/selections/**', route => {
    state.selections.push({ path: new URL(route.request().url()).pathname, ...route.request().postDataJSON() });
    return route.fulfill({ json: { job_id: 'b'.repeat(32) } });
  });
  await page.route(/\/api\/(?!workspaces\/ws1\/designer\/knowledge|knowledge\/selections)/, route => {
    if (!new URL(route.request().url()).pathname.startsWith('/api/')) return route.fallback();
    const path = new URL(route.request().url()).pathname;
    state.other.push(`${route.request().method()} ${path}`);
    // the viewer is a client, never an operator: an admin read is refused, as it is for a client
    return path.startsWith('/api/admin') ? route.fulfill({ status: 403, json: { detail: 'no' } }) : route.fulfill({ json: {} });
  });
  return state;
}

async function mount(page: Page, choice: FixtureChoice, query = '') {
  const state = await host(page);
  await page.addInitScript(value => { (window as unknown as { choiceFixture: unknown }).choiceFixture = value; }, choice);
  await page.goto(`/e2e/designer-cards.html?card=pagechoice${query}`);
  return state;
}
const card = (page: Page) => page.getByRole('region', { name: 'Choose what your agent reads' });
/** Opens a section by its route unless it is open already (the first section with a suggestion starts open). */
async function open(c: Locator, route: string) {
  const header = c.getByRole('button', { name: new RegExp(`^\\${route}`) });
  if ((await header.getAttribute('aria-expanded')) !== 'true') await header.click();
}
const handOffs = (page: Page) => page.evaluate(() => (window as unknown as { handOffs?: string[] }).handOffs ?? []);
const noSideways = (page: Page) => page.evaluate(() => document.documentElement.scrollWidth <= document.documentElement.clientWidth + 1);

test('T05.59 the card groups the plan, pre-ticks the brain\'s pick, and sends nothing before the click', async ({ page }) => {
  await viewAs(page, 'advanced');                                  // U4: the estimate in dollars is an Advanced-view figure
  const state = await mount(page, choiceOf());
  const c = card(page);
  await expect(c.getByRole('heading', { name: 'Choose what your agent reads' })).toBeVisible();
  await expect(c).toContainText('shop.example.com');
  await expect(c).toContainText('31 pages in 4 sections, from the site\'s sitemap.');
  await expect(c.locator('.page-choice__title').nth(1)).toHaveText('Contact us');             // a Latin title starts with a capital
  await expect(c.locator('.page-choice__examples').first()).toContainText('Contact us, Pricing, Model pricing');
  // quick picks: pressed when the selection equals them
  const picks = c.getByRole('group', { name: 'Quick pick' });
  await expect(picks.getByRole('button', { name: 'Brain\'s pick 14' })).toHaveAttribute('aria-pressed', 'true');
  await expect(picks.getByRole('button', { name: 'Everything 31' })).toHaveAttribute('aria-pressed', 'false');
  // sections: tri-state box, route in mono, a name, the "Suggested" badge, "picked of total"
  const top = c.getByRole('checkbox', { name: 'All 6 pages under /' }), blog = c.getByRole('checkbox', { name: 'All 17 pages under /blog' });
  await expect(top).toHaveAttribute('aria-checked', 'true');
  await expect(blog).toHaveAttribute('aria-checked', 'false');
  await expect(c.getByText('Suggested')).toHaveCount(3);                       // the blog has none
  await expect(c.getByText('6 of 6').first()).toBeVisible();
  // one page off makes its section "mixed"; the whole section on again makes it ticked
  await c.getByRole('button', { name: /^\/tools/ }).click();
  await c.getByRole('checkbox', { name: 'text to image (/tools/text-to-image)' }).click();
  await expect(c.getByRole('checkbox', { name: 'All 5 pages under /tools' })).toHaveAttribute('aria-checked', 'mixed');
  await expect(c.getByText('13 of 31 pages · about 13K tokens · estimated cost $0.04')).toBeVisible();
  await c.getByRole('checkbox', { name: 'All 5 pages under /tools' }).click();
  await expect(c.getByRole('checkbox', { name: 'All 5 pages under /tools' })).toHaveAttribute('aria-checked', 'true');
  await expect(c.getByRole('button', { name: 'Read 14 pages' })).toBeEnabled();
  await expect(c.getByText('An estimate. Nothing is read until you press the button.')).toBeVisible();
  // nothing was asked of the host (beyond reading the knowledge state) and nothing was handed off
  expect(state.selections).toEqual([]);
  expect(state.other.filter(request => !request.startsWith('GET '))).toEqual([]);              // not one write of any kind
  expect(await handOffs(page)).toEqual([]);
});

test('T05.59 choose and read: the exact tick list is selected for the run that reads it, then a summary follows the reading', async ({ page }) => {
  const state = await mount(page, choiceOf());
  const c = card(page);
  state.jobs = [job({ state: 'selected' })];                  // the host lists the selection as soon as it is issued
  await c.getByRole('checkbox', { name: 'All 17 pages under /blog' }).click();
  await c.getByRole('button', { name: 'Clear' }).click();
  await c.getByRole('checkbox', { name: 'All 3 pages under /landing' }).click();
  await c.getByRole('checkbox', { name: 'All 5 pages under /tools' }).click();
  await c.getByRole('button', { name: 'Read 8 pages' }).click();
  await expect.poll(() => state.selections.length).toBe(1);
  expect(state.selections[0]).toMatchObject({ path: '/api/knowledge/selections/pages', index: INDEX, run_id: 'run-2' });
  const urls = state.selections[0].urls as string[];
  expect(urls).toHaveLength(8);
  expect(new Set(urls)).toEqual(new Set([...['developers', 'organizations', 'tutorial'].map(s => `${SITE}/landing/${s}`),
    ...['ai-agents', 'image-restyle', 'object-recolor', 'remove-background', 'text-to-image'].map(s => `${SITE}/tools/${s}`)]));
  const asked = await handOffs(page);
  expect(asked).toHaveLength(1);
  expect(asked[0]).toMatch(/chose 8 pages/);   // the card's hand-off, in the client's own words
  expect(asked[0]).not.toContain('anthropic');             // the designer learns the pages only from the platform
  // the card collapses into a read-only summary: the count, the sections, and a progress bar fed by the knowledge jobs
  const summary = page.getByRole('region', { name: 'You chose 8 of 31 pages' });
  await expect(summary).toBeVisible();
  await expect(summary.getByRole('list', { name: 'Chosen pages in each section' })).toContainText('/landing');
  await expect(summary.getByRole('list', { name: 'Chosen pages in each section' })).toContainText('/tools');
  await expect(summary.getByRole('checkbox')).toHaveCount(0);
  const bar = summary.getByRole('progressbar', { name: 'Pages read' });
  await expect(bar).toHaveAttribute('aria-valuenow', '0');
  await expect(summary.getByRole('button', { name: 'Choose again' })).toHaveCount(0);        // a reading is waiting: not now
  // the host's job changes while the page polls it
  state.jobs = [job({ state: 'running', pages_read: 3 })];
  await expect(summary.getByText('Reading pages')).toBeVisible({ timeout: 8000 });
  await expect(summary.getByRole('button', { name: 'Choose again' })).toHaveCount(0);        // not while it is reading
  state.jobs = [job({ state: 'complete', pages_read: 8 })];
  await expect(summary.getByText('8 pages read')).toBeVisible({ timeout: 8000 });
  await expect(summary.getByRole('progressbar', { name: 'Pages read' })).toHaveAttribute('aria-valuenow', '8');
  await expect(summary.getByText('The brain checks what came through')).toBeVisible();
  await shot(page, 'summary-done');
  // "Choose again" brings the card back with the earlier choice ticked
  await summary.getByRole('button', { name: 'Choose again' }).click();
  await expect(card(page).getByRole('button', { name: 'Read 8 pages' })).toBeVisible();
});

test('T05.59 a note alone is an ordinary message and makes no selection; a note with pages travels with them', async ({ page }) => {
  const state = await mount(page, choiceOf());
  const c = card(page);
  await c.getByRole('button', { name: 'Clear' }).click();
  await expect(c.getByRole('button', { name: 'Tick a page to read' })).toBeDisabled();
  await c.getByRole('button', { name: /Something else\?/ }).click();
  const note = c.getByRole('textbox', { name: 'Your note to the brain' });
  await note.fill('Only read the pricing story, and ignore the blog');
  await expect(c.getByRole('button', { name: 'Send note to the brain' })).toBeEnabled();
  await c.getByRole('button', { name: 'Send note to the brain' }).click();
  await expect.poll(async () => (await handOffs(page)).length).toBe(1);
  expect(await handOffs(page)).toEqual(['Only read the pricing story, and ignore the blog']);
  expect(state.selections).toEqual([]);
  const summary = page.getByRole('region', { name: 'You sent a note to the brain' });
  await expect(summary.getByText('Only read the pricing story, and ignore the blog')).toBeVisible();
  await expect(summary.getByRole('progressbar')).toHaveCount(0);
  // choose again, with pages and a note: one hand-off message carries both, and the selection is the pages only
  await summary.getByRole('button', { name: 'Choose again' }).click();
  const again = card(page);
  await again.getByRole('button', { name: 'Brain\'s pick 14' }).click();
  await again.getByRole('button', { name: /Something else\?/ }).click();
  await again.getByRole('textbox', { name: 'Your note to the brain' }).fill('Skip the privacy page');
  await again.getByRole('button', { name: 'Read 14 pages' }).click();
  await expect.poll(() => state.selections.length).toBe(1);
  const asked = await handOffs(page);
  expect(asked).toHaveLength(2);
  expect(asked[1]).toMatch(/chose 14 pages/);
  expect(asked[1]).toContain('My note: Skip the privacy page');
  expect(state.selections[0].urls).toHaveLength(14);
  // "Remove note" closes the note and forgets it
  await page.getByRole('region', { name: 'You chose 14 of 31 pages' }).getByRole('button', { name: 'Choose again' }).click();
  await card(page).getByRole('button', { name: /Something else\?/ }).click();
  await card(page).getByRole('textbox', { name: 'Your note to the brain' }).fill('draft');
  await card(page).getByRole('button', { name: 'Remove note' }).click();
  await expect(card(page).getByRole('textbox', { name: 'Your note to the brain' })).toHaveCount(0);
  await card(page).getByRole('button', { name: /Something else\?/ }).click();
  await expect(card(page).getByRole('textbox', { name: 'Your note to the brain' })).toHaveValue('');
});

test('T05.59 the filter narrows pages by title or path, opens the sections that match and says when nothing does', async ({ page }) => {
  await mount(page, choiceOf());
  const c = card(page);
  const filter = c.getByRole('searchbox', { name: 'Filter pages' });
  await filter.fill('pricing');
  await expect(c.getByRole('checkbox', { name: 'pricing (/pricing)' })).toBeVisible();
  await expect(c.getByRole('checkbox', { name: 'model pricing (/model-pricing)' })).toBeVisible();
  await expect(c.getByRole('button', { name: /^\/tools/ })).toHaveCount(0);                   // no match there: the section is not listed
  await expect(c.getByRole('button', { name: /^\/ Top-level pages/ })).toHaveAttribute('aria-expanded', 'true');
  await filter.fill('/tools/remove');
  await expect(c.getByRole('checkbox', { name: 'remove background (/tools/remove-background)' })).toBeVisible();
  await filter.fill('دما');                                                                  // a Persian slug is found by its own letters
  await expect(c.getByRole('checkbox', { name: /دما در هوش مصنوعی/ })).toBeVisible();
  await filter.fill('zzzz');
  await expect(c.getByText('No page matches "zzzz". Try a shorter word, or clear the filter.')).toBeVisible();
  await filter.fill('');
  await expect(c.getByRole('button', { name: /^\/tools/ })).toBeVisible();
});

test('T05.59 a huge section shows 100 pages at a time, never thousands of rows', async ({ page }) => {
  await mount(page, choiceOf({}, [bigSection(2500)]));
  const c = card(page);
  await expect(c.getByText('2,500 pages in 1 section')).toBeVisible();
  await expect(c.getByRole('button', { name: /Everything/ })).toHaveCount(0);                // more than the 200 a selection can hold
  await open(c, '/blog');
  const rows = c.locator('.page-choice__page');
  await expect(rows).toHaveCount(100);
  await c.getByRole('button', { name: 'Show 100 more pages' }).click();
  await expect(rows).toHaveCount(200);
  expect(await page.locator('[role=checkbox]').count()).toBeLessThan(250);
  // a selection holds at most 200 pages: the whole section is refused with the reason, not sent
  await c.getByRole('checkbox', { name: 'All 2,500 pages under /blog' }).click();
  await expect(c.getByText('At most 200 pages can be read at once. Untick 2,300 pages to go on.')).toBeVisible();
  await expect(c.getByRole('button', { name: 'Read 2,500 pages' })).toBeDisabled();
});

test('T05.59 a sitemap is untrusted: only http(s) addresses are links and titles are plain text', async ({ page }) => {
  const evil = { url: 'javascript:alert(1)', title: '<img src=x onerror="window.__pwned=1">', path: '/x', noise: [], suggested: true };
  const html = { ...pageOf('/blog/<b>bold</b>', true), title: '<b>bold</b> <script>window.__pwned=2</script>' };
  const ok = pageOf('/blog/real-page', true);
  const choice = choiceOf({}, [{ route: '/blog', total: 3, suggested: 3, pages: [evil, html, ok] }]);
  await mount(page, choice);
  const c = card(page);
  await open(c, '/blog');
  await expect(c.locator('.page-choice__page')).toHaveCount(3);
  await expect(c.locator('a[href^="javascript:"]')).toHaveCount(0);
  await expect(c.locator('.page-choice__open')).toHaveCount(2);                              // the javascript: page has no link at all
  const link = c.getByRole('link', { name: 'Open /blog/real-page in a new tab' });
  await expect(link).toHaveAttribute('href', `${SITE}/blog/real-page`);
  await expect(link).toHaveAttribute('target', '_blank');
  await expect(link).toHaveAttribute('rel', /noopener/);
  await expect(c.locator('.page-choice__title').nth(1)).toHaveText('<b>bold</b> <script>window.__pwned=2</script>');   // shown as the text it is
  expect(await c.locator('img, script, b').count()).toBe(0);
  expect(await page.evaluate(() => (window as unknown as { __pwned?: number }).__pwned)).toBeUndefined();
});

test('T05.59 a busy designer refuses the hand-off: nothing is selected and the card stays', async ({ page }) => {
  await page.addInitScript(() => { (window as unknown as { refuseHandOff: boolean }).refuseHandOff = true; });
  const state = await mount(page, choiceOf());
  await card(page).getByRole('button', { name: 'Read 14 pages' }).click();
  await expect(card(page).getByRole('alert')).toContainText('Your designer is busy');
  expect(state.selections).toEqual([]);
  await expect(card(page).getByRole('button', { name: 'Read 14 pages' })).toBeEnabled();
});

test('T05.59 the keyboard reaches every control and the card has no sideways scroll on a phone', async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 844 });
  await mount(page, choiceOf());
  const c = card(page);
  const section = c.getByRole('checkbox', { name: 'All 17 pages under /blog' });
  await section.focus();
  await page.keyboard.press('Space');
  await expect(section).toHaveAttribute('aria-checked', 'true');
  await page.keyboard.press('Space');
  await expect(section).toHaveAttribute('aria-checked', 'false');
  await page.keyboard.press('Tab');
  await page.keyboard.press('Enter');                                                        // the section's own button opens it
  await expect(c.getByRole('button', { name: /^\/blog/ })).toHaveAttribute('aria-expanded', 'true');
  expect(await noSideways(page), 'sideways scroll at phone width').toBe(true);
  await c.scrollIntoViewIfNeeded();
  await shot(page, 'phone-en-dark');
});

for (const theme of ['dark', 'light'] as const) for (const [name, size] of [['desktop', { width: 1440, height: 1000 }], ['phone', { width: 390, height: 900 }]] as const) {
  test(`T05.59 screenshots: ${name}, ${theme}, English and Persian, Simple view and Advanced view`, async ({ page }) => {
    await page.setViewportSize(size);
    await page.addInitScript(value => localStorage.setItem('agentogami_theme', value), theme);
    await page.emulateMedia({ colorScheme: theme, reducedMotion: 'reduce' });
    // The view is set outright each time (the last init script wins), so no shot depends on what an earlier one stored.
    const forceView = (mode: 'simple' | 'advanced') => page.addInitScript(([key, value]) => localStorage.setItem(key, value), [viewStorageKey(''), mode]);
    for (const [lang, view] of [['en', 'simple'], ['fa', 'simple'], ['en', 'advanced']] as const) {
      await forceView(view);
      await mount(page, choiceOf(), lang === 'fa' ? '&lang=fa' : '');
      const c = page.locator('.page-choice').first();
      await expect(c.getByRole('checkbox').first()).toBeVisible();
      await page.locator('html').evaluate((element, value) => element.setAttribute('data-theme', value), theme);   // the fixture page has no theme script
      expect(await noSideways(page), `${name} ${theme} ${lang} ${view}`).toBe(true);
      if (lang === 'fa') expect(await page.evaluate(() => document.documentElement.dir)).toBe('rtl');
      // Simple has no dollars at all; Advanced adds the estimate
      if (lang === 'en') expect(await c.innerText()).toContain(view === 'advanced' ? 'estimated cost $0.04' : '14 of 31 pages');
      if (view === 'simple') expect(await c.innerText()).not.toContain('$');
      await shotOf(c, `card-${name}-${theme}-${lang}${view === 'advanced' ? '-advanced' : ''}`);
    }
  });
}

test('T05.59 reduced motion: the chevron and the bars do not animate', async ({ page }) => {
  await page.emulateMedia({ reducedMotion: 'reduce' });
  await mount(page, choiceOf());
  const durations = await card(page).locator('.page-choice__chevron, .page-choice__meter > span').evaluateAll(
    elements => elements.map(element => getComputedStyle(element).transitionDuration));
  expect(durations.length).toBeGreaterThan(0);
  expect(durations.every(value => parseFloat(value) < 0.001), JSON.stringify(durations)).toBe(true);   // the global rule shortens every transition to ~0
});

// ---- in the Studio: the card is under the brain's message, comes back after a reload, and the click is the hand-off ------------------

const WS = 'ws_123456789abc';
const planRun = { run_id: 'run_a', status: 'completed', output: 'I mapped the site and suggest the pricing, contact and tool pages.', partial: null,
  limit_reason: null, verification_status: 'not_requested', pending_approvals: [], unresolved_operations: [],
  usage: { settled: { amount: 0, currency: 'USD' }, held: { amount: 0, currency: 'USD' } } };

async function studioHost(page: Page, choice: FixtureChoice | null, hold: Promise<void> | null) {
  // `choiceFails` and `knowledgeFails` answer that many reads with `failWith` first (owner bug 2026-11-01: a read that failed left no card and no word).
  const messages = [
    { role: 'user', parts: [{ kind: 'text', text: 'Read my site, shop.example.com', id: 'run_a:0:0' }] },
    { role: 'assistant', parts: [{ kind: 'text', text: 'I mapped the site and suggest the pricing, contact and tool pages.', id: 'run_a:1:0' }] }];
  // `messages` and `latest` are the saved conversation; a test may add a later turn to them
  const state = { runs: [] as Record<string, unknown>[], selections: [] as Record<string, unknown>[], jobs: [] as unknown[], choice, choiceReads: 0, hold,
    choiceFails: 0, knowledgeFails: 0, failWith: 500, messages: messages as unknown[], latest: 'run_a', nextRun: 'run_b' };
  await page.route('**/v1/**', route => route.fulfill({ json: { pending: [], agents: [], workspaces: [], choices: [] } }));
  await page.route(/\/api\//, async route => {
    const request = route.request();
    const path = new URL(request.url()).pathname;
    if (!path.startsWith('/api/')) return route.fallback();
    if (path.includes('/brain/runs/') && state.hold) await state.hold;          // a test may keep the turn's saved result from arriving
    if (path.endsWith('/designer/page-choice')) state.choiceReads += 1;
    const fail = () => route.fulfill({ status: state.failWith, json: { detail: 'The site map could not be read.' } });
    if (path.endsWith('/designer/page-choice') && state.choiceFails > 0) { state.choiceFails -= 1; return fail(); }
    if (path.endsWith('/designer/page-choice')) return state.choice ? route.fulfill({ json: state.choice }) : route.fulfill({ json: null });
    if (path.endsWith('/designer/knowledge') && state.knowledgeFails > 0) { state.knowledgeFails -= 1; return fail(); }
    if (path.endsWith('/designer/knowledge')) return route.fulfill({ json: { workspace_id: WS, index: INDEX, available: true, jobs: state.jobs, sources: [] } });
    if (path === '/api/knowledge/selections/pages') { state.selections.push(request.postDataJSON()); return route.fulfill({ json: { job_id: 'b'.repeat(32) } }); }
    if (path.endsWith('/runs') && request.method() === 'POST') { state.runs.push(request.postDataJSON()); return route.fulfill({ status: 202, json: { run_id: state.nextRun } }); }
    if (path.includes('/events')) return route.abort();
    return route.fulfill({ json: path.endsWith('/brain/transcript') ? { session_id: `brain:${WS}`, latest_run_id: state.latest, messages: state.messages }
      : path.endsWith('/mode') ? { session_id: `brain:${WS}`, selected_mode: 'chat', updated_at: null }
      : path.endsWith('/status') ? { workspace_id: WS, client_agent_id: 'agent' }
      : path.endsWith('/composition') ? { report: { ok: false, refusals: [], composition: null, validation: null } }
      : path.endsWith('/spec/current') ? { version: null, resolved: null }
      : path === '/api/home' ? { agents: [] } : path === '/api/inbox' ? { count: 0, approvals: [], questions: [] }
      : path.includes('/brain/runs/') ? { ...planRun, run_id: path.split('/').at(-1) } : {} });
  });
  return state;
}
async function studio(page: Page, choice: FixtureChoice | null, hold: Promise<void> | null = null, before?: (state: StudioState) => void) {
  const state = await studioHost(page, choice, hold);
  before?.(state);
  await page.goto(`/workspaces/${WS}/studio`);
  return state;
}
type StudioState = Awaited<ReturnType<typeof studioHost>>;
const inChat = (page: Page) => page.getByRole('complementary', { name: 'Design conversation' });

test('T05.59 the card sits under the brain\'s message, and a reload brings it back; nothing is sent before the click', async ({ page }) => {
  const state = await studio(page, choiceOf({ call_id: 'call_9' }));
  const chat = inChat(page);
  await expect(chat.getByText('I mapped the site and suggest the pricing, contact and tool pages.').first()).toBeVisible();
  const c = chat.getByRole('region', { name: 'Choose what your agent reads' });
  await expect(c).toBeVisible();
  // it follows the brain's message in the conversation, before the message box
  expect(await chat.evaluate(root => {
    const message = [...root.querySelectorAll('.studio-msg')].filter(element => element.textContent?.includes('I mapped the site')).at(-1);
    const card = root.querySelector('.page-choice');
    return !!message && !!card && Boolean(message.compareDocumentPosition(card) & Node.DOCUMENT_POSITION_FOLLOWING);
  })).toBe(true);
  await expect(c.getByRole('button', { name: 'Brain\'s pick 14' })).toHaveAttribute('aria-pressed', 'true');
  await page.reload();
  await expect(inChat(page).getByRole('region', { name: 'Choose what your agent reads' })).toBeVisible();
  expect(state.runs).toEqual([]);
  expect(state.selections).toEqual([]);
  await shot(page, 'studio-card-dark');
});

test('T05.59 in the Studio the click starts the designer run, issues the selection for it, and the summary stays under the first message', async ({ page }) => {
  const state = await studio(page, choiceOf());
  const c = inChat(page).getByRole('region', { name: 'Choose what your agent reads' });
  await expect(c).toBeVisible();
  state.jobs = [job({ run_id: 'run_b', state: 'selected' })];
  await c.getByRole('checkbox', { name: 'All 5 pages under /tools' }).click();            // 9 ticked now
  await c.getByRole('button', { name: /Something else\?/ }).click();
  await c.getByRole('textbox', { name: 'Your note to the brain' }).fill('Please skip the terms page');
  const readsBeforeClick = state.choiceReads;
  await c.getByRole('button', { name: 'Read 9 pages' }).click();
  await expect.poll(() => state.selections.length).toBe(1);
  expect(state.runs).toHaveLength(1);
  expect(String(state.runs[0].input)).toMatch(/^I chose \d+ pages? of my website on the card\. Please read/);
  expect(String(state.runs[0].input)).toContain('My note: Please skip the terms page');
  // only Studio's page sentence is marked as the platform's; the person's note stays their own words
  expect(state.runs[0].platform_text).toBe('I chose 9 pages of my website on the card. Please read them.');
  expect(state.selections[0]).toMatchObject({ index: INDEX, run_id: 'run_b' });
  expect(state.selections[0].urls).toHaveLength(9);
  const summary = inChat(page).getByRole('region', { name: 'You chose 9 of 31 pages' });
  await expect(summary).toBeVisible();
  await expect(summary.getByText('Please skip the terms page')).toBeVisible();
  await expect(page).toHaveURL(/run=run_b/);
  // the new turn settles and the card is asked for again: it is still there, and still the summary (a later turn never takes it away)
  await expect.poll(() => state.choiceReads, { timeout: 10000 }).toBeGreaterThan(readsBeforeClick);
  await expect(summary).toBeVisible();
  await expect(inChat(page).getByRole('region', { name: 'You chose 9 of 31 pages' })).toHaveCount(1);
  // and it is still under the first message, not under the new run's turn
  expect(await inChat(page).evaluate(root => {
    const message = [...root.querySelectorAll('.studio-msg')].find(element => element.textContent?.includes('I mapped the site'));
    const card = root.querySelector('.page-choice');
    return !!message && !!card && Boolean(message.compareDocumentPosition(card) & Node.DOCUMENT_POSITION_FOLLOWING);
  })).toBe(true);
});

// UI review 2026-11-29, quick win 3: both real tester builds died at the page picker. They typed "everything except the blog" instead of
// pressing the button on a card buried in a 52-row list. The button now stays in view, and a person who types is told where it is.
test('quick win 3: the Read button stays in view under a long list, and typing while the card is open points to it with a jump link', async ({ page }) => {
  await page.setViewportSize({ width: 1440, height: 700 });
  const state = await studio(page, choiceOf());
  const chat = inChat(page);
  const c = chat.getByRole('region', { name: 'Choose what your agent reads' });
  await expect(c).toBeVisible();
  await c.getByRole('button', { name: /^\/blog/ }).click();                       // the long section open: the card is taller than the pane
  const read = c.getByRole('button', { name: 'Read 14 pages' });
  await chat.locator('.designer-conversation-scroll').evaluate(node => { node.scrollTop = 0; });
  const inView = async () => { const box = await read.boundingBox(); return !!box && box.y >= 0 && box.y + box.height <= 700; };
  await expect.poll(inView, { message: 'the button is in the visible part of the pane without scrolling to it' }).toBe(true);
  // no hint before anything is typed; the card's own button is the call to action
  const hint = chat.getByRole('status').filter({ hasText: 'Press “Read 14 pages” on the card above' });
  await expect(hint).toHaveCount(0);
  await chat.getByRole('textbox', { name: 'Message your designer' }).fill('i want everything except the blog');
  await expect(hint).toBeVisible();
  await expect(hint.getByRole('link', { name: 'Go to the card' })).toBeVisible();
  // the jump link brings the card to the top of the pane; nothing is sent by it or by typing
  await hint.getByRole('link', { name: 'Go to the card' }).click();
  // (measured from the pane's own top: the page itself never scrolls, proof round 1 bug 7, so the pane is where the card moves)
  const pane = chat.locator('.designer-conversation-scroll');
  await expect.poll(async () => (await c.boundingBox())!.y - (await pane.boundingBox())!.y, { message: 'the card was scrolled to' }).toBeLessThan(40);
  expect(await page.evaluate(() => window.scrollY)).toBe(0);
  expect(state.runs).toEqual([]);
  expect(state.selections).toEqual([]);
  // a person who unticks everything has no button to point to; one who empties the box has nothing to be reminded of
  await chat.getByRole('textbox', { name: 'Message your designer' }).fill('');
  await expect(hint).toHaveCount(0);
});

test('quick win 3: once the card has been sent there is no reminder, and no card means none either', async ({ page }) => {
  const state = await studio(page, choiceOf());
  const chat = inChat(page);
  const c = chat.getByRole('region', { name: 'Choose what your agent reads' });
  state.jobs = [job({ run_id: 'run_b', state: 'selected' })];
  await c.getByRole('button', { name: 'Read 14 pages' }).click();
  await expect(chat.getByRole('region', { name: 'You chose 14 of 31 pages' })).toBeVisible();
  await chat.getByRole('textbox', { name: 'Message your designer' }).fill('and what about the blog?');
  await expect(chat.getByRole('status').filter({ hasText: 'on the card above' })).toHaveCount(0);
});

test('T05.59 after a reload the host\'s record of the choice shows the summary and the reading\'s progress', async ({ page }) => {
  const urls = ['/pricing', '/contact-us', '/tools/ai-agents'].map(path => SITE + path);
  const state = await studio(page, choiceOf({ selection: { job_id: 'b'.repeat(32), run_id: 'run_b', state: 'running', urls } }));
  state.jobs = [job({ run_id: 'run_b', state: 'running', pages_read: 1 })];
  await page.reload();
  const summary = inChat(page).getByRole('region', { name: 'You chose 3 of 31 pages' });
  await expect(summary).toBeVisible();
  await expect(summary.getByText('Reading pages')).toBeVisible();
  await expect(summary.getByRole('progressbar', { name: 'Pages read' })).toHaveAttribute('aria-valuenow', '1');
  await expect(inChat(page).getByRole('checkbox')).toHaveCount(0);
  state.jobs = [job({ run_id: 'run_b', state: 'complete', pages_read: 3 })];
  await expect(summary.getByText('3 pages read')).toBeVisible({ timeout: 8000 });
  await expect(summary.getByRole('button', { name: 'Choose again' })).toBeVisible();
});

test('T05.59 a brain that has mapped no site shows no card', async ({ page }) => {
  await studio(page, null);
  await expect(inChat(page).getByText('I mapped the site').first()).toBeVisible();
  await expect(page.locator('.page-choice')).toHaveCount(0);
  await expect(inChat(page).getByRole('alert')).toHaveCount(0);                 // "nothing mapped" is not an error
});

// Owner bug 2026-11-01: the brain said "I pre-ticked 18 pages on the card under this message" and the person saw no card, no error and
// no way to ask again, while every turn the brain insisted the card was there. A read that fails is now said in the conversation, with
// a Retry, and the card comes back when the read works.
for (const failWith of [500, 503] as const) test(`T05.59 a page-choice read that fails (${failWith}) is said in the conversation with Retry, never a silent gap`, async ({ page }) => {
  const state = await studio(page, choiceOf(), null, value => { value.choiceFails = 99; value.failWith = failWith; });
  const chat = inChat(page);
  await expect(chat.getByText('I mapped the site').first()).toBeVisible();
  const alert = chat.getByRole('alert').filter({ hasText: 'The list of pages to choose from could not be loaded' });
  await expect(alert).toBeVisible();
  await expect(alert).toContainText('Nothing has been read.');
  await expect(chat.getByRole('region', { name: 'Choose what your agent reads' })).toHaveCount(0);
  state.choiceFails = 0;
  await alert.getByRole('button', { name: 'Load the page list again' }).click();
  await expect(chat.getByRole('region', { name: 'Choose what your agent reads' })).toBeVisible();
  await expect(alert).toHaveCount(0);
  expect(state.runs).toEqual([]);
  expect(state.selections).toEqual([]);
});

// S1-R2-03: an agent with no site map whose one read fails for a passing reason (a busy host) is asked again quietly: no red box
for (const failWith of [500, 503] as const) test(`T05.59 a page-choice read that fails twice (${failWith}) on an agent with no site map shows nothing`, async ({ page }) => {
  // the turn's saved result is held, so no settled turn reads the list again: only the page's own first read counts
  await studio(page, null, new Promise<void>(() => {}), value => { value.choiceFails = 2; value.failWith = failWith; });
  const chat = inChat(page);
  await expect(chat.getByText('I mapped the site').first()).toBeVisible();
  await page.waitForTimeout(4000);   // the quiet second read has answered
  await expect(chat.getByRole('alert')).toHaveCount(0);
  await expect(page.locator('.page-choice')).toHaveCount(0);
});

// Review ratchet: a 403 is the owner-only rule, not a passing failure: it is said in its own words, with no Retry that could never work.
test('T05.59 a page-choice read refused as not the owner (403) says so, with no Retry', async ({ page }) => {
  const state = await studio(page, choiceOf(), null, value => { value.choiceFails = 99; value.failWith = 403; });
  const chat = inChat(page);
  await expect(chat.getByText('I mapped the site').first()).toBeVisible();
  const alert = chat.getByRole('alert').filter({ hasText: 'The list of pages to choose from could not be loaded' });
  await expect(alert).toBeVisible();
  await expect(alert).toContainText("Only this agent's owner can choose the pages it reads.");
  await expect(alert.getByRole('button')).toHaveCount(0);
  await expect(chat.getByRole('region', { name: 'Choose what your agent reads' })).toHaveCount(0);
  expect(state.runs).toEqual([]);
  expect(state.selections).toEqual([]);
});

test('T05.59 a plan whose run has no saved message in the conversation still shows its card, after the conversation', async ({ page }) => {
  await studio(page, choiceOf({ run_id: 'run_elsewhere' }));
  await expect(inChat(page).getByText('I mapped the site').first()).toBeVisible();
  await expect(inChat(page).getByRole('region', { name: 'Choose what your agent reads' })).toBeVisible();
  await expect(inChat(page).getByRole('region', { name: 'Choose what your agent reads' })).toHaveCount(1);
});

test('T05.59 a plan this page cannot read (a field of the wrong type) is an honest error with Retry, not a missing card', async ({ page }) => {
  // the turn's saved result is held, so no settled turn reads the plan again before the Retry does
  const state = await studio(page, { ...choiceOf(), total: 'many' } as unknown as FixtureChoice, new Promise<void>(() => {}));
  const alert = inChat(page).getByRole('alert').filter({ hasText: 'The list of pages to choose from could not be loaded' });
  await expect(alert).toBeVisible();
  state.choice = choiceOf();
  await alert.getByRole('button', { name: 'Load the page list again' }).click();
  await expect(inChat(page).getByRole('region', { name: 'Choose what your agent reads' })).toBeVisible();
});

for (const failWith of [500, 403] as const) test(`T05.59 the card stays when its knowledge read fails (${failWith}), says why it cannot send yet, and Retry enables it`, async ({ page }) => {
  const state = await studio(page, choiceOf(), null, value => { value.knowledgeFails = 99; value.failWith = failWith; });
  const c = inChat(page).getByRole('region', { name: 'Choose what your agent reads' });
  await expect(c).toBeVisible();
  const read = c.getByRole('button', { name: 'Read 14 pages' });
  await expect(read).toBeDisabled();
  const alert = c.getByRole('alert').filter({ hasText: 'could not be read' });
  await expect(alert).toBeVisible();
  state.knowledgeFails = 0;
  await alert.getByRole('button', { name: 'Try again' }).click();
  await expect(read).toBeEnabled();
  await expect(c.getByRole('alert')).toHaveCount(0);
});

test('T05.59 Simple view shows pages, with no tokens and no dollars; the estimate is labelled as one', async ({ page }) => {
  await viewAs(page, 'simple');
  await mount(page, choiceOf());
  const c = card(page);
  await expect(c.getByText('14 of 31 pages', { exact: true })).toBeVisible();   // quick win 7 (UI review 2026-11-29): "about 14K tokens" is dropped
  await expect(c).not.toContainText('tokens');
  await expect(c).not.toContainText('$');
  await expect(c.getByText('An estimate. Nothing is read until you press the button.')).toBeVisible();
});

test('G6 the card says where the list came from when the sitemap was not used, in English and in Persian', async ({ page }) => {
  const note = "The site's sitemap points to another site, so the pages were found by following links.";
  await mount(page, choiceOf({ source: 'links', note, truncated: true }));
  const c = card(page);
  await expect(c.getByRole('note')).toHaveText(note);
  await expect(c).toContainText('found by following the site\'s links');
  await expect(c).toContainText('the discovery limit');
  await page.addInitScript(() => localStorage.setItem('agentogami_studio_language', 'fa'));
  await page.goto('/e2e/designer-cards.html?card=pagechoice&lang=fa');
  await expect(page.locator('.page-choice').getByRole('note')).toContainText('نقشهٔ سایت');          // the host's fixed sentence, in Persian
  await expect(page.locator('.page-choice')).toContainText('از روی پیوندهای سایت پیدا شد');
});

for (const [lang, query] of [['English', ''], ['Persian', '&lang=fa']] as const) {
  test(`T05.59 the hand-off messages are in the person\'s language, in plain words with no tool names (${lang})`, async ({ page }) => {
    const state = await mount(page, choiceOf(), query);
    const fa = query !== '';
    const c = page.locator('.page-choice').first();
    await c.getByRole('button', { name: fa ? 'خواندن ۱۴ صفحه' : 'Read 14 pages' }).click();
    await expect.poll(() => state.selections.length).toBe(1);
    const asked = await handOffs(page);
    expect(asked).toHaveLength(1);
    if (fa) {
      expect(asked[0]).toBe('من ۱۴ صفحه از وب‌سایتم را در کارت برگزیدم. لطفاً آن‌ها را بخوانید.');
      expect(asked[0]).not.toMatch(/I chose/);
    } else {
      expect(asked[0]).toBe('I chose 14 pages of my website on the card. Please read them.');
    }
    expect(asked[0]).not.toMatch(/get_page_selection|ingest_|remove_source/);   // the client's own words: no internal tool names
    expect(asked[0]).not.toContain('anthropic');
  });
}

test('T05.59 the button waits until the Studio can take the click: disabled with a reason, no request, then the hand-off and selection', async ({ page }) => {
  // The saved result of the turn on screen has not arrived: the card is already there (the conversation is read) but handOff would refuse.
  let release!: () => void;
  const hold = new Promise<void>(resolve => { release = resolve; });
  const state = await studio(page, choiceOf(), hold);
  const c = inChat(page).getByRole('region', { name: 'Choose what your agent reads' });
  await expect(c).toBeVisible();
  const read = c.getByRole('button', { name: 'Read 14 pages' });
  await expect(read).toBeDisabled();
  await expect(c.getByText('Getting your conversation ready. You can choose in a moment.')).toBeVisible();
  await expect(read).toHaveAccessibleDescription('Getting your conversation ready. You can choose in a moment.');
  await read.click({ force: true });                                        // even a forced click makes no request
  await page.waitForTimeout(300);
  expect(state.runs).toEqual([]);
  expect(state.selections).toEqual([]);
  await expect(c.getByRole('alert')).toHaveCount(0);                          // and no "busy" error: the card never invited it
  release();
  await expect(read).toBeEnabled({ timeout: 10000 });
  await expect(c.getByText('Getting your conversation ready.')).toHaveCount(0);
  await read.click();
  await expect.poll(() => state.selections.length).toBe(1);
  expect(state.runs).toHaveLength(1);
  expect(String(state.runs[0].input)).toMatch(/^I chose \d+ pages? of my website on the card\. Please read/);
  expect(state.selections[0]).toMatchObject({ index: INDEX, run_id: 'run_b' });
});

test(' the person answers the card in words: the brain re-ticks the same card under its reply, and only the click reads', async ({ page }) => {
  // Owner bug 2026-11-29: both tester builds stopped here. The person typed "everything except the blog" instead of pressing the
  // button on a card far up the conversation, and the brain could not change the ticks. Now its later reply re-ticks the card.
  const onlyPricing = choiceOf({ pick: { run_id: 'run_a', call_id: 's1' } }, undefined);
  for (const section of onlyPricing.sections) for (const entry of section.pages) entry.suggested = entry.path === '/pricing';
  const state = await studio(page, onlyPricing);
  const chat = inChat(page);
  const c = chat.getByRole('region', { name: 'Choose what your agent reads' });
  await expect(c.getByRole('button', { name: 'Read 1 page' })).toBeEnabled();
  await expect(c.getByText('Updated by the brain')).toHaveCount(0);            // the first pick is the plan's own turn: no "updated"
  await c.getByRole('heading', { name: 'Choose what your agent reads' }).scrollIntoViewIfNeeded();
  await shot(page, 'cardwords-before');
  // the person types instead of clicking; the brain's turn re-ticks the card (the host now answers the pick of that turn)
  state.nextRun = 'run_w';
  const words = choiceOf({ pick: { run_id: 'run_w', call_id: 's2' } });         // the fixture's pick: everything but the blog, 14 pages
  // what the host holds once that turn has settled (Studio reads the card again only then)
  state.messages = [...state.messages,
    { role: 'user', parts: [{ kind: 'text', text: 'everything except the blog', id: 'run_w:0:0' }] },
    { role: 'assistant', parts: [{ kind: 'text', text: 'Done: 14 pages ticked, the blog left out. Press "Read 14 pages" on the card to start.', id: 'run_w:1:0' }] }];
  state.latest = 'run_w';
  state.choice = words;
  await chat.getByRole('textbox', { name: 'Message your designer' }).fill('everything except the blog');
  await page.getByRole('button', { name: 'Send', exact: true }).click();
  await expect.poll(() => state.runs.length).toBe(1);
  expect(state.selections).toEqual([]);                                         // words are a message, never a selection
  const again = chat.getByRole('region', { name: 'Choose what your agent reads' });
  await expect(again.getByRole('button', { name: 'Read 14 pages' })).toBeVisible({ timeout: 10000 });
  await expect(again.getByText('Updated by the brain')).toBeVisible();
  await expect(again.getByRole('checkbox', { name: 'All 17 pages under /blog' })).toHaveAttribute('aria-checked', 'false');
  await expect(again.getByRole('checkbox', { name: 'All 5 pages under /tools' })).toHaveAttribute('aria-checked', 'true');
  await expect(chat.getByRole('region', { name: 'Choose what your agent reads' })).toHaveCount(1);     // the same card, moved, not a second
  // it is under the reply that changed it, after the person's words
  expect(await chat.evaluate(root => {
    const reply = [...root.querySelectorAll('.studio-msg')].find(element => element.textContent?.includes('Done: 14 pages ticked'));
    const card = root.querySelector('.page-choice');
    return !!reply && !!card && Boolean(reply.compareDocumentPosition(card) & Node.DOCUMENT_POSITION_FOLLOWING);
  })).toBe(true);
  expect(state.selections).toEqual([]);                                         // the re-tick made no request of its own
  await chat.getByText('Done: 14 pages ticked').first().scrollIntoViewIfNeeded();
  await shot(page, 'cardwords-after-reply-and-card');
  await shot(page, 'cardwords-after-thread');
  await page.setViewportSize({ width: 390, height: 844 });
  await expect(again.getByText('Updated by the brain')).toBeVisible();
  expect(await noSideways(page)).toBe(true);
  await chat.getByText('Done: 14 pages ticked').first().scrollIntoViewIfNeeded();
  await shot(page, 'cardwords-after-390');
  // in Persian the line reads right to left, from the same keys
  await page.evaluate(() => localStorage.setItem('agentogami_studio_language', 'fa'));
  await page.reload();
  await expect(inChat(page).getByText('به‌روزشده توسط طراح')).toBeVisible();
  await inChat(page).getByText('به‌روزشده توسط طراح').scrollIntoViewIfNeeded();
  await shot(page, 'cardwords-after-fa-390');
  await page.evaluate(() => localStorage.setItem('agentogami_studio_language', 'en'));
  await page.setViewportSize({ width: 1440, height: 900 });
  await page.reload();
  await expect(again.getByRole('button', { name: 'Read 14 pages' })).toBeEnabled();
  // only the click reads: one hand-off and one selection of exactly the ticks shown
  state.nextRun = 'run_r';
  await again.getByRole('button', { name: 'Read 14 pages' }).click();
  await expect.poll(() => state.selections.length).toBe(1);
  expect(state.selections[0]).toMatchObject({ index: INDEX, run_id: 'run_r' });
  const shown = words.sections.flatMap(section => section.pages).filter(entry => entry.suggested).map(entry => entry.url);
  expect(state.selections[0].urls).toEqual(shown);
});
