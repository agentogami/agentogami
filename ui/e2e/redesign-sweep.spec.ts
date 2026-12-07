import { expect, test, type Page } from '@playwright/test';
import { mkdirSync, writeFileSync } from 'node:fs';
import { join } from 'node:path';
import { mockHost } from './chat-fixtures';
import { HASH, journeyHost, liveView, moveTo, STEPS, teamDoor, WS, type JourneyState, type Step } from './journey-fixtures';
import { audit, type Finding } from './sweep-audit';

/** Studio redesign slice 13, the sweep (plan 2026-11-29, section 6 "Looks"): every screen a non-expert meets, on a phone (390 px), in
 * English and Persian, light and dark, with reduced motion asked for. On each one `audit` measures what the agentogami-ui definition of done
 * asks: no sideways scroll, Persian laid out right to left, text contrast, no motion of its own, a name on every control, and a focus
 * order that stays on screen with a ring. The host is answered at the network edge (journey-fixtures); nothing here writes.
 * SHOT_DIR, when set, receives one screenshot per screen and look; build/sweep/<look>.json lists every finding. */
const agent = `/workspaces/${WS}/agent`;
const quiet = 'Help my customers with return questions from my shop website.';
const stamp = (hoursAgo: number) => new Date(Date.now() - hoursAgo * 3_600_000).toISOString();
const ok = { state: 'ok' };
const row = (id: string, preview: string, over: Record<string, unknown> = {}) => ({ session_id: id, started: stamp(30), last_active: stamp(2),
  channel: 'widget', language: 'en', turns: 4, up: 1, down: 0, flag: 0, visitor: { kind: 'none', id: null }, preview, source: 'live', outcome: 'answered',
  unhappy: false, sentiment: 'neutral', reply_ms: 2400, cost_micro: 41_000, tags: [], ...over });
const ROWS = [row('s1', 'Can I return shoes I bought 40 days ago without the receipt?'),
  row('s2', 'سفارشم دیر رسید، می‌توانم پسش بدهم؟', { language: 'fa', outcome: 'handed_off', unhappy: true, down: 1, sentiment: 'negative' }),
  row('s3', 'Where is my refund for order 18273?', { outcome: 'unfinished', reply_ms: null, cost_micro: null })];
const numbers = { period: 'this_week', first_day: '2026-11-23', last_day: '2026-11-29', feedback: true, signals: true, conversations: 25, answered: 22,
  handed_off: 1, not_picked_up: 0, failed: 0, unfinished: 2, asked: 10, resolved: 5, said_no: 1, unconfirmed: 4, thumbs_up: 4, thumbs_down: 1, unsure: 3,
  people: 18, solved: 15, unhappy: 3, negative: 2, replies: 40, reply_p50_ms: 1800, cost_micro: 2_500_000, currency: 'USD', first_word_calls: 0, first_word_p50_ms: null };
const digest = { period: 'this_week', first_day: '2026-11-23', last_day: '2026-11-29', pays_in: 'currency', left_out: 0,
  agents: [{ workspace_id: WS, name: 'Returns helper', state: 'measured', live: ok, numbers, credits: null, solved_percent: 60 }] };
const team = liveView({ status: 'live', version: { name: 'Returns helper', version: 'v1', spec_hash: HASH }, can_stop: true, audience: 'internal',
  public_chat: 'internal', team_chat: 'ready', public_key: 'gl0123456789abcdef012345' });

type Screen = { name: string; open: (page: Page, state: JourneyState) => Promise<void> };
const talk = (step: Step): Screen => ({ name: `talk-${step}`, open: async (page, state) => {
  moveTo(state, step);
  await page.goto(`${agent}/design`);
  await expect(page.getByText(quiet).first()).toBeVisible({ timeout: 15_000 });
} });
const at = (name: string, path: string, step: Step, ready: (page: Page) => Promise<void>, live?: Record<string, unknown>): Screen => ({ name, open: async (page, state) => {
  moveTo(state, step);
  if (live) state.live = live;
  await page.goto(path);
  await ready(page);
} });
const heading = (page: Page) => expect(page.getByRole('heading', { level: 1 }).first()).toBeVisible({ timeout: 15_000 });
const SECTIONS = ['build', 'tests', 'tools', 'files', 'checks', 'activity', 'developers', 'webhooks', 'feedback', 'key'] as const;

const SCREENS: Screen[] = [
  at('home', '/', 'live', page => expect(page.getByRole('textbox').first()).toBeVisible({ timeout: 15_000 })),
  ...STEPS.map(talk),
  at('try-page', `${agent}/try`, 'built', page => expect(page.getByRole('textbox').first()).toBeVisible({ timeout: 15_000 })),
  at('conversations', `${agent}/conversations`, 'live', page => expect(page.getByText(ROWS[0].preview)).toBeVisible({ timeout: 15_000 })),
  at('settings', `${agent}/settings`, 'live', heading),
  at('settings-team', `${agent}/settings`, 'live', heading, team),
  ...SECTIONS.map(section => at(`advanced-${section}`, `${agent}/advanced/${section}`, 'live', heading)),
  at('team-chat', `/workspaces/${WS}/chat`, 'live', page => expect(page.getByRole('textbox').first()).toBeVisible({ timeout: 15_000 }), team),
];

async function host(page: Page) {
  const state = await journeyHost(page, 'live');
  await teamDoor(page);
  await page.route(url => url.pathname === '/api/home/digest', route => route.fulfill({ json: digest }));
  await page.route(url => url.pathname.startsWith(`/api/workspaces/${WS}/conversations`), route => {
    const path = new URL(route.request().url()).pathname.slice(`/api/workspaces/${WS}/conversations`.length);
    if (path === '/numbers') return route.fulfill({ json: numbers });
    if (path === '' || path === '/') return route.fulfill({ json: { items: ROWS, next_cursor: null, live: ok, test: ok } });
    return route.fulfill({ status: 404, json: { detail: 'none' } });
  });
  return state;
}

const LOOKS = [['en', 'light'], ['en', 'dark'], ['fa', 'light'], ['fa', 'dark']] as const;
test.use({ viewport: { width: 390, height: 844 } });

for (const [language, theme] of LOOKS) {
  test(`every screen on a phone, ${language}, ${theme}, reduced motion: nothing scrolls sideways, reads backwards, fades out, moves or hides focus`, async ({ page }, info) => {
    test.setTimeout(300_000);
    await page.emulateMedia({ colorScheme: theme, reducedMotion: 'reduce' });
    await page.addInitScript(([value, lang]) => { localStorage.setItem('agentogami_theme', value); localStorage.setItem('agentogami_studio_language', lang); }, [theme, language]);
    const state = await host(page);
    const look = `390-${language}-${theme}`;
    const findings: (Finding & { screen: string })[] = [];
    // a screen that breaks is the worst finding of all
    let current = 'start';
    page.on('pageerror', error => findings.push({ kind: 'crash', where: 'page', what: error.message.slice(0, 120), screen: current }));
    const dir = process.env.SHOT_DIR;
    if (dir) mkdirSync(dir, { recursive: true });
    for (const screen of SCREENS) {
      current = screen.name;
      await screen.open(page, state);
      await page.waitForTimeout(400);
      if (dir) await page.screenshot({ path: join(dir, `sweep-${screen.name}-${look}.png`), fullPage: true });
      findings.push(...(await audit(page)).map(found => ({ ...found, screen: screen.name })));
    }
    // the visitor's public chat page, in the visitor's language
    current = 'public-chat';
    await mockHost(page, { config: { language } });
    await page.goto('/chat.html');
    await expect(page.locator('section.chat-surface')).toBeVisible();
    if (dir) await page.screenshot({ path: join(dir, `sweep-public-chat-${look}.png`), fullPage: true });
    findings.push(...(await audit(page)).map(found => ({ ...found, screen: 'public-chat' })));
    expect(state.posts, 'the sweep only reads').toEqual([]);
    mkdirSync('../build/sweep', { recursive: true });
    writeFileSync(`../build/sweep/${look}.json`, JSON.stringify(findings, null, 2));
    info.annotations.push({ type: 'sweep', description: `${findings.length} findings` });
    console.log(`sweep ${look}: ${findings.length} findings\n` + findings.map(found => `  ${found.screen} ${found.kind}: ${found.where} ${found.what}`).join('\n'));
    if (process.env.SWEEP_REPORT !== '1') expect(findings.map(found => `${found.screen} ${found.kind}: ${found.where} ${found.what}`)).toEqual([]);
  });
}

test('the audit itself: a page built with one of each problem gives one finding of each kind', async ({ page }) => {
  await page.emulateMedia({ reducedMotion: 'reduce' });
  await page.setContent(`<html dir="rtl"><body style="margin:0;background:#fff;color:#111">
    <div style="width:600px">wide</div>
    <p dir="ltr">سلام</p>
    <p>Done.</p>
    <p>از 2026-11-23 تا 2026-11-29</p>
    <p style="width:80px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis">a sentence of many words cut short</p>
    <p style="color:#bbb">pale words</p>
    <span style="display:inline-block;animation:spin 1s linear infinite">x</span><style>@keyframes spin{to{transform:rotate(1turn)}}</style>
    <button aria-label="Close"></button><button></button>
    <a href="#a" tabindex="2" style="outline:none;box-shadow:none">jump</a>
  </body></html>`);
  const kinds = (await audit(page)).map(found => found.kind);
  for (const kind of ['sideways', 'direction', 'cut', 'contrast', 'motion', 'name', 'focus'] as const) expect(kinds, kind).toContain(kind);
  expect(kinds.filter(kind => kind === 'name')).toHaveLength(1);   // the labelled icon button has a name
  expect(kinds.filter(kind => kind === 'direction')).toHaveLength(3);
});
