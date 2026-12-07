// Lane B helpers: stack addresses, the offline gateway's admin API, a small HTTP client for the host, pages at the four
// screen profiles (desktop / phone x English / Persian), screenshots into $E2E_B_HOME/screens, and a step ledger.
import { expect, type Browser, type BrowserContext, type Page } from '@playwright/test';
import { execFileSync, spawnSync } from 'node:child_process';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';

export const HOME = process.env.E2E_B_HOME ?? path.join(os.homedir(), 'agentogami-temp/claude-gates/stage5/e2e-b');
export const UI = process.env.E2E_B_UI ?? 'http://127.0.0.1:28180';
export const API = process.env.E2E_B_API ?? 'http://127.0.0.1:28100';
export const GW = process.env.E2E_B_GW ?? 'http://127.0.0.1:28190';
export const SCREENS = path.join(HOME, 'screens');
export const LOGS = path.join(HOME, 'logs');
fs.mkdirSync(SCREENS, { recursive: true });
fs.mkdirSync(LOGS, { recursive: true });

function stackEnv(): Record<string, string> {
  const file = path.join(HOME, 'stack/generated/stack.env');
  const out: Record<string, string> = {};
  for (const line of fs.readFileSync(file, 'utf8').split('\n')) {
    if (line.includes('=') && !line.startsWith('#')) out[line.slice(0, line.indexOf('='))] = line.slice(line.indexOf('=') + 1);
  }
  return out;
}
export type Who = 'owner' | 'second' | 'ops' | 'outsider' | `b${1 | 2 | 3 | 4 | 5 | 6 | 7 | 8}` | `c${number}`;   // b1..b8: one designer each (a person may have only 2 active tasks, and every self-test takes one)
export const token = (who: Who = 'owner') => stackEnv()[`AGENTOGAMI_SECRET_TOKENS_${who.toUpperCase()}`];

// ---- compose control: ONLY the e2e-b project -----------------------------------------------------------------------
export function compose(...args: string[]): string {
  const gen = path.join(HOME, 'stack/generated');
  return execFileSync('docker', ['compose', '-p', 'e2e-b', '--env-file', path.join(gen, 'stack.env'), '--env-file', path.join(gen, 'stack.mode.env'),
    '-f', path.join(HOME, 'stack/compose.yaml'), ...args], { encoding: 'utf8', timeout: 240_000, env: { ...process.env, E2E_B_HOME: HOME } });
}
export function containerLogs(container: string, since?: string): string {
  const r = spawnSync('docker', ['logs', ...(since ? ['--since', since] : []), container], { encoding: 'utf8', maxBuffer: 256 * 1024 * 1024 });
  return `${r.stdout}\n${r.stderr}`;   // the host's logging writes to stderr
}
export const appLogs = (since?: string) => containerLogs('e2e-b-app-1', since);
export async function waitHealthy(timeoutMs = 90_000) {
  const end = Date.now() + timeoutMs;
  for (;;) {
    try { const r = await fetch(`${API}/api/healthz`); if (r.ok) return; } catch { /* not up */ }
    if (Date.now() > end) throw new Error('the app did not become healthy');
    await new Promise(r => setTimeout(r, 500));
  }
}

// ---- the offline gateway -----------------------------------------------------------------------------------------
export type GwEntry = { n: number; kind: string; tool: string | null; tools: string[]; tools_sha: string; human: string; has_tool_result: boolean;
  n_messages: number; prefix_len?: number; prefix_common?: number | null; first_changed?: number | null;
  cache: { cache_read_input_tokens: number; cache_creation_input_tokens: number }; conversation?: string; tool_args?: string };
export const gw = {
  post: async (p: string, body: unknown) => (await fetch(`${GW}/__e2e/${p}`, { method: 'POST', body: JSON.stringify(body) })).json(),
  script: (when: string, plan: string) => gw.post('script', { when, plan }),
  scriptObj: (when: string, obj: Record<string, unknown>) => gw.post('script', { when, ...obj }),
  reset: () => gw.post('reset', {}),
  mode: (m: Record<string, unknown>) => gw.post('mode', m),
  release: (name: string) => gw.post('release', { name }),
  total: async () => ((await (await fetch(`${GW}/__e2e/requests?since=999999`)).json()) as { total: number }).total,
  since: async (n: number) => ((await (await fetch(`${GW}/__e2e/requests?since=${n}`)).json()) as { entries: GwEntry[] }).entries,
  body: async (n: number) => {
    const r = await fetch(`${GW}/__e2e/body?n=${n}`);
    if (!r.ok) throw new Error(`the gateway keeps no body of request ${n} (${r.status})`);
    return r.json();
  },
};

// ---- the host's HTTP API as a person's client calls it ------------------------------------------------------------
export class Api {
  constructor(public who: Who = 'owner', public base = API) {}
  async call(method: string, p: string, body?: unknown, ok: number[] = [200, 201, 202, 204]): Promise<any> {
    const r = await fetch(this.base + p, { method, headers: { Authorization: `Bearer ${token(this.who)}`, ...(body === undefined ? {} : { 'Content-Type': 'application/json' }) },
      body: body === undefined ? undefined : JSON.stringify(body) });
    const text = await r.text();
    if (!ok.includes(r.status)) throw new Error(`${method} ${p} -> HTTP ${r.status}: ${text.slice(0, 300)}`);
    try { return text ? JSON.parse(text) : null; } catch { return text; }
  }
  get = (p: string, ok?: number[]) => this.call('GET', p, undefined, ok);
  post = (p: string, b?: unknown, ok?: number[]) => this.call('POST', p, b ?? {}, ok);
  put = (p: string, b?: unknown, ok?: number[]) => this.call('PUT', p, b ?? {}, ok);
  async workspace(): Promise<string> { return (await this.post('/api/workspaces', {})).workspace_id; }
  async mode(ws: string, selected: 'chat' | 'work') { return this.put(`/api/workspaces/${ws}/sessions/brain:${ws}/mode`, { selected_mode: selected }); }
  async start(ws: string, input: string, mode?: 'chat' | 'work'): Promise<string> {
    const r = await this.post(`/api/sessions/brain:${ws}/runs`, { input, request_key: crypto.randomUUID(), ...(mode ? { mode } : {}) });
    return r.run_id;
  }
  async wait(runId: string, until: (s: string) => boolean = s => ['completed', 'failed', 'cancelled', 'limit_reached'].includes(s), timeoutMs = 120_000) {
    const end = Date.now() + timeoutMs;
    for (;;) {
      const r = await this.get(`/api/runs/${runId}`);
      if (until(r.status)) return r;
      if (Date.now() > end) throw new Error(`run ${runId} still ${r.status} after ${timeoutMs} ms`);
      await new Promise(res => setTimeout(res, 400));
    }
  }
}

// ---- pages at the four screen profiles ----------------------------------------------------------------------------
export type Viewport = 'desktop' | 'phone';
export type Lang = 'en' | 'fa';
/** E2E_B_PROFILE=phone-en | desktop-fa | phone-fa (| desktop-en): runs the SINGLE-profile specs (15, 40, 50, 70 3.2-3.4, 80) at that profile instead of
 *  their own (desktop, English). Every page opened through openContext takes it, step ids and screenshot names get the profile as a suffix. Unset: no change. */
export const SOLO_PROFILE = process.env.E2E_B_PROFILE ?? '';
export const SOLO: { vp: Viewport; lang: Lang } | undefined = SOLO_PROFILE
  ? { vp: SOLO_PROFILE.split('-')[0] as Viewport, lang: SOLO_PROFILE.split('-')[1] as Lang } : undefined;
export const PROFILES: { vp: Viewport; lang: Lang }[] = [
  { vp: 'desktop', lang: 'en' }, { vp: 'phone', lang: 'en' }, { vp: 'desktop', lang: 'fa' }, { vp: 'phone', lang: 'fa' }];
const SIZES = { desktop: { width: 1280, height: 900 }, phone: { width: 390, height: 844 } };

export async function openContext(browser: Browser, opts: { vp?: Viewport; lang?: Lang; who?: Who; advanced?: boolean; slow?: boolean; rawToken?: string } = {}): Promise<BrowserContext> {
  const { who = 'owner', advanced } = opts;
  const vp = SOLO?.vp ?? opts.vp ?? 'desktop', lang = SOLO?.lang ?? opts.lang ?? 'en';
  const ctx = await browser.newContext({ viewport: SIZES[vp], locale: lang === 'fa' ? 'fa-IR' : 'en-US', deviceScaleFactor: vp === 'phone' ? 2 : 1,
    hasTouch: vp === 'phone', isMobile: vp === 'phone' });
  const t = opts.rawToken ?? token(who);
  await ctx.addInitScript(([tok, language, adv]) => {
    try {
      localStorage.setItem('agentogami_token', tok as string);
      localStorage.setItem('agentogami_studio_language', language as string);
      if (adv !== undefined) localStorage.setItem('agentogami_view_mode', adv ? 'advanced' : 'simple');
    } catch { /* storage is optional */ }
  }, [t, lang, advanced]);
  contextLang.set(ctx, lang);
  return ctx;
}

// ---- the words of the page, per language ----------------------------------------------------------------------------------
// The Studio is Persian when the person's language is Persian (05.57): its buttons, status lines and cards are Persian words, so a
// step that runs at a Persian profile finds them by these names. English stays exactly as it was. Region and list `aria-label`s
// (`Designer response`, `Run activity`, `Tool activity`, `Work needed`, `User menu`, `Message your designer`, ...) are stable
// English hooks in both languages and are used as they are.
const PERSIAN_DIGITS = '۰۱۲۳۴۵۶۷۸۹';
export const faDigits = (n: number | string) => String(n).replace(/\d/g, d => PERSIAN_DIGITS[Number(d)]);
const WORDS_EN = {
  chat: 'Chat', work: 'Work', send: 'Send', stop: 'Stop', done: 'Done', inProgress: 'In progress',
  ended: /Done|Stopped|Failed/, stoppingOrStopped: /Stopping|Stopped by you/, stoppedByYou: 'Stopped by you',
  waiting: /Waiting for approval/, elapsed: /\d+s/, doneTimed: /Done · \d+s/,
  allowOnce: 'Allow once', deny: 'Deny', requestChanges: 'Request changes', sendChanges: 'Send change request',
  expires: /Expires in \d+:\d\d/, allowedLine: /You allowed (this action|this task) once\./,
  switchToWork: 'Switch to Work and run', keepMode: 'Keep current mode', stopAndSwitch: /Stop and switch|Stopping/,
  stopFirst: (mode: string) => `Stop this run before switching to ${mode}.`,
  offerNeeds: /needs to run a task/, kept: 'Your original message is kept',
  messageAgent: 'Message your agent', agentPane: 'Agent', reviewTitle: 'Review your agent',
  inboxApproval: 'Approval needed', reviewAction: 'Review action', closeReview: 'Close review', openRun: 'Open run',
  inboxEmpty: 'No approvals or questions pending', inboxLink: (n: number) => new RegExp(`Inbox, ${n} approvals and questions pending`),
};
const WORDS_FA: typeof WORDS_EN = {
  chat: 'گفتگو', work: 'کار', send: 'ارسال', stop: 'توقف', done: 'انجام شد', inProgress: 'در جریان',
  ended: /انجام شد|متوقف شد|ناموفق/, stoppingOrStopped: /در حال توقف|با درخواست شما متوقف شد/, stoppedByYou: 'با درخواست شما متوقف شد',
  waiting: /در انتظار تأیید شما/, elapsed: /[\d۰-۹]+\s*(ثانیه|دقیقه)/, doneTimed: /انجام شد · [\d۰-۹]+ ثانیه/,
  allowOnce: 'یک‌بار اجازه بده', deny: 'رد کردن', requestChanges: 'درخواست تغییر', sendChanges: 'ارسال درخواست تغییر',
  expires: /[\d۰-۹]+:[\d۰-۹]{2}\s*تا انقضا/, allowedLine: /مجاز کردید/,
  switchToWork: 'رفتن به حالت «کار» و اجرا', keepMode: 'حالت فعلی بماند', stopAndSwitch: /توقف و تغییر حالت|در حال توقف/,
  stopFirst: (mode: string) => `پیش از رفتن به حالت «${mode}»، این اجرا را متوقف کنید.`,
  offerNeeds: /یک کار را اجرا کند/, kept: 'پیام اصلی شما نگه داشته شده است',
  messageAgent: 'به دستیار خود پیام بدهید', agentPane: 'دستیار', reviewTitle: 'دستیار خود را بازبینی کنید',
  inboxApproval: 'نیاز به تأیید', reviewAction: 'بازبینی کار', closeReview: 'بستن بازبینی', openRun: 'باز کردن اجرا',
  inboxEmpty: 'تأیید یا پرسشی در انتظار نیست', inboxLink: (n: number) => new RegExp(`صندوق ورودی، (${n}|${faDigits(n)}) تأیید و پرسش در انتظار`),
};
export const WORDS: Record<Lang, typeof WORDS_EN> = { en: WORDS_EN, fa: WORDS_FA };
const contextLang = new WeakMap<BrowserContext, Lang>();
/** The words of the language this page was opened in (English for a page that was not opened through openContext/openPage). */
export const wordsOf = (page: Page) => WORDS[contextLang.get(page.context()) ?? 'en'];

// The Studio's other strings by their English text: the reverse of the message files of the tree under test (build/ui/src/i18n/messages), so a
// step that names a control or a line in English finds its Persian twin at a Persian profile. An English text that has no message throws.
const messageFiles = (lang: Lang) => [`${lang}.json`, `agent.${lang}.json`, `run.${lang}.json`, `shell.${lang}.json`];
const readMessages = (lang: Lang): Record<string, string> => Object.assign({}, ...messageFiles(lang).map(f => JSON.parse(fs.readFileSync(path.join(HOME, 'build/ui/src/i18n/messages', f), 'utf8'))));
let byEnglish: Map<string, string> | undefined;
export function tr(lang: Lang, en: string): string {
  if (lang === 'en') return en;
  if (!byEnglish) {
    const english = readMessages('en'), persian = readMessages('fa');
    byEnglish = new Map(Object.entries(english).map(([key, text]) => [text, persian[key]]));
  }
  const found = byEnglish.get(en);
  if (found === undefined) throw new Error(`the Studio has no Persian message for ${JSON.stringify(en)}`);
  return found;
}
/** A regular expression made of English literals (alternatives with | allowed), in the page's language. */
export function trRe(lang: Lang, re: RegExp): RegExp {
  if (lang === 'en') return re;
  const literal = (alt: string) => alt.replace(/\\([.?*+()\[\]{}^$|\\/])/g, '$1');
  const alts = re.source.split('|').map(a => tr(lang, literal(a)).replace(/[.*+?^${}()|[\]\\]/g, '\\$&'));
  return new RegExp(alts.join('|'), re.flags);
}
export const T = (page: Page, en: string) => tr(contextLang.get(page.context()) ?? 'en', en);
export const TRe = (page: Page, re: RegExp) => trRe(contextLang.get(page.context()) ?? 'en', re);
export const langOf = (page: Page): Lang => contextLang.get(page.context()) ?? 'en';

export const consoleErrors = new WeakMap<Page, string[]>();
export async function openPage(browser: Browser, opts: Parameters<typeof openContext>[1] = {}): Promise<Page> {
  const ctx = await openContext(browser, opts);
  const page = await ctx.newPage();
  const errors: string[] = [];
  consoleErrors.set(page, errors);
  page.on('pageerror', e => errors.push(`pageerror: ${e.message}`));
  page.on('console', m => { if (m.type() === 'error') errors.push(`console: ${m.text().slice(0, 240)}`); });
  page.on('response', r => { if (r.status() >= 500) errors.push(`HTTP ${r.status()} ${r.request().method()} ${new URL(r.url()).pathname}`); });
  return page;
}

const soloName = (name: string) => (SOLO_PROFILE ? `${name.replace(/-(desktop|phone)-(en|fa)$/, '')}-${SOLO_PROFILE}` : name);
export async function shot(page: Page, name: string, opts: { full?: boolean } = {}): Promise<string> {
  const file = path.join(SCREENS, `${soloName(name)}.png`);
  await page.screenshot({ path: file, fullPage: opts.full ?? false });
  return file;
}

// ---- the step ledger: every step of every spec appends one line; the report is built from it ---------------------------
export type Status = 'PASS' | 'FAIL' | 'NOT REACHABLE OFFLINE' | 'INFO';
export function record(id: string, title: string, status: Status, note = '', shots: string[] = []) {
  if (SOLO_PROFILE && !id.endsWith(`-${SOLO_PROFILE}`)) { id = `${id}-${SOLO_PROFILE}`; title = `${title} (${SOLO_PROFILE})`; }
  fs.appendFileSync(process.env.E2E_B_LEDGER ?? path.join(LOGS, 'ledger.jsonl'), JSON.stringify({ ts: new Date().toISOString(), id, title, status, note, shots: shots.map(s => path.relative(HOME, s)) }) + '\n');
}
export function stepper(page: () => Page | undefined, failures: string[]) {
  return async (id: string, title: string, fn: () => Promise<string | void | { note?: string; shots?: string[] }>) => {
    try {
      const out = await fn();
      const note = typeof out === 'string' ? out : out?.note ?? '';
      const shots = typeof out === 'object' && out && 'shots' in out ? out.shots ?? [] : [];
      record(id, title, 'PASS', note, shots);
    } catch (e) {
      const message = e instanceof Error ? e.message.split('\n').slice(0, 6).join(' | ') : String(e);
      let shots: string[] = [];
      try { const p = page(); if (p) shots = [await shot(p, `FAIL-${id.replace(/[^a-z0-9.-]/gi, '_')}`)]; } catch { /* the page may be gone */ }
      record(id, title, 'FAIL', message.slice(0, 700), shots);
      failures.push(`${id} ${title}: ${message.slice(0, 300)}`);
    }
  };
}
export const finish = (failures: string[]) => expect(failures, failures.join('\n')).toEqual([]);

export const sleep = (ms: number) => new Promise(r => setTimeout(r, ms));
export const uniq = (p = '') => `${p}${Date.now().toString(36)}${Math.random().toString(36).slice(2, 6)}`;

// ---- scenario helpers ---------------------------------------------------------------------------------------------
export const SANDBOX_DIGEST = 'sha256:e41613d42d4891e4930f79523f93f81bbc7632584ec65e36ab055f41a800b41e';
export const PERSIAN_STORY = 'روزی روزگاری کافه‌ای کوچک در خیابان در آبی بود؛ هر صبح بوی نان تازه و قهوهٔ داغ می‌پیچید و مشتری‌ها، با لبخند و گپ‌های کوتاه، '
  + 'می‌خواستند فقط چند دقیقه کنار پنجره بنشینند. صاحب کافه می‌گفت: «اینجا هر کسی می‌تواند آرام بگیرد.» ☕🙂 نیم‌فاصله‌ها باید درست بمانند.';
export const ENGLISH_STORY = 'Once upon a time there was a small cafe on Blue Door Street. Every morning it smelled of fresh bread and hot coffee, and the regulars '
  + 'liked to sit by the window for a few quiet minutes. The owner used to say: "Everybody can slow down here." ☕🙂 Emoji and quotes must survive.';

/** A workspace in the wanted mode, opened on its Design tab, with the composer ready. */
export async function openDesign(page: Page, api: Api, opts: { mode?: 'chat' | 'work'; ws?: string } = {}): Promise<string> {
  const ws = opts.ws ?? await api.workspace();
  await api.mode(ws, opts.mode ?? 'work');
  await page.goto(`${UI}/workspaces/${ws}/agent/design`);
  await expect(page.getByLabel('Message your designer')).toBeVisible();
  const W = wordsOf(page);
  await expect(page.getByRole('button', { name: opts.mode === 'chat' ? W.chat : W.work, exact: true })).toHaveAttribute('aria-pressed', 'true');
  return ws;
}
export async function say(page: Page, text: string) {
  const box = page.getByLabel('Message your designer');
  await box.fill(text);
  const send = page.getByRole('button', { name: wordsOf(page).send, exact: true });
  await expect(send).toBeEnabled();
  await send.click();
}
export const lastResponse = (page: Page) => page.locator('[aria-label="Designer response"]').last();

/** A sandbox task for this workspace's brain session: one create_task call with an execution scope, approved through the API. */
export async function makeTask(api: Api, ws: string, tag: string): Promise<string> {
  const objective = `run the experiment ${tag}`;
  await gw.script(objective, `[[tool create_task {"objective":"${objective}","constraints":["Stay small."],"done_criteria":["It ran."],"limits":{"spend":100000,"max_runs":1},`
    + `"execution_scope":{"goal":"${objective}","image_digest":"${SANDBOX_DIGEST}","egress_hosts":[],"credential_refs":[],"package_index":null,"expires_at":"2037-12-31T00:00:00Z"}}]] [[say Task ready.]]`);
  const before = await gw.total();
  const run = await api.start(ws, `Please ${objective}.`, 'work');
  await api.wait(run, s => s === 'waiting_approval');
  for (const a of (await api.get('/api/approvals')).filter((x: any) => x.run_id === run)) await api.post(`/api/approvals/${a.approval_id}`, { decision: 'approve', revision: a.revision });
  await api.wait(run);
  const entries = (await gw.since(before)).filter(e => e.n > 0);
  for (const e of entries.reverse()) {
    if (!e.has_tool_result) continue;
    const body = await gw.body(e.n);
    const blocks = body.messages.at(-1).content.filter((b: any) => b.type === 'tool_result');
    const text = JSON.stringify(blocks);
    const m = text.match(/task_[0-9a-f]{64}/);
    if (m) return m[0];
  }
  throw new Error('the task id was not found in the gateway log');
}
