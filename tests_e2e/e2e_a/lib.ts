/** Lane A (project e2e-a): shared helpers for the designer-journey specs.
 *
 * The stack under test is the one `stack.sh up` starts (ui 18290, app 18210, scripted gateway 19210). Nothing here calls a live
 * model: every model reply comes from `gateway.py`, which the specs steer through its `/__e2e/` controls.
 * Screenshots go to `$E2E_A_SCREENS` (default ~/agentogami-temp/claude-gates/stage5/e2e-a-rerun/screens), named
 * `<step>__<project>.png` where the project is `<desktop|phone>-<en|fa>`. */
import { test as base, expect, type APIRequestContext, type Locator, type Page, type TestInfo } from '@playwright/test';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';

export const HOME = process.env.E2E_A_HOME_DIR ?? path.join(os.homedir(), 'agentogami-temp/claude-gates/stage5/e2e-a-rerun');
export const SCREENS = process.env.E2E_A_SCREENS ?? path.join(HOME, 'screens');
export const LOGS = process.env.E2E_A_LOGS ?? HOME;
export const UI = process.env.E2E_A_UI ?? 'http://127.0.0.1:18290';
export const APP = process.env.E2E_A_APP ?? 'http://127.0.0.1:18210';
export const GATEWAY = process.env.E2E_A_GATEWAY ?? 'http://127.0.0.1:19210';
const tokens = JSON.parse(fs.readFileSync(path.join(HOME, 'stack/generated/tokens.json'), 'utf8')) as { owner: string; other: string };
export const OWNER = tokens.owner;
export const OTHER = tokens.other;
fs.mkdirSync(SCREENS, { recursive: true });

export const CAFE = 'I run Blue Door Cafe. Customers keep asking about opening hours, delivery and returns. Please design a chatbot that answers them.';
export const CAFE_FA = 'من کافه در آبی را اداره می‌کنم. مشتریان مدام درباره ساعت کاری، ارسال و بازگرداندن سفارش می‌پرسند. لطفاً یک ربات برای پاسخ به آنها طراحی کنید.';
export const BUILD = 'Looks right. Please build it.';
export const BUILD_FA = 'درست است. لطفاً بساز.';

export type Lang = 'en' | 'fa';
type Options = { lang: Lang };
type Fixtures = {
  api: Api; gw: Gateway; shot: (name: string, target?: Page | Locator) => Promise<string>; watch: Watch;
  signedIn: (page: Page, token?: string) => Promise<void>; text: Text;
};

/** The words the product shows in this run's language where the specs assert them (English only; Persian runs assert layout and direction). */
export type Text = { cafe: string; build: string; isFa: boolean };

export class Api {
  constructor(private ctx: APIRequestContext, private token: string) {}
  private h() { return { Authorization: `Bearer ${this.token}` }; }
  async get(p: string) { return this.ctx.get(APP + p, { headers: this.h() }); }
  async post(p: string, data?: unknown) { return this.ctx.post(APP + p, { headers: this.h(), data: data ?? {} }); }
  async put(p: string, data?: unknown) { return this.ctx.put(APP + p, { headers: this.h(), data: data ?? {} }); }
  async json(p: string) { const r = await this.get(p); expect(r.ok(), `${p} ${r.status()}`).toBe(true); return r.json(); }
  async workspaces(): Promise<{ workspace_id: string }[]> { return (await this.json('/api/workspaces')).workspaces; }
  async createWorkspace(): Promise<string> {
    const r = await this.post('/api/workspaces', {}); expect(r.status()).toBe(201);
    const id = (await r.json()).workspace_id as string;
    const mode = await this.put(`/api/workspaces/${id}/sessions/brain:${id}/mode`, { selected_mode: 'work' }); expect(mode.ok()).toBe(true);
    return id;
  }
  async send(ws: string, input: string, key = crypto.randomUUID()): Promise<string> {
    const r = await this.post(`/api/sessions/brain:${ws}/runs`, { input, request_key: key, mode: 'work' });
    expect(r.status(), await r.text()).toBe(202);
    return (await r.json()).run_id as string;
  }
  async run(id: string) { return this.json(`/api/runs/${id}`); }
  /** Waits for a run to reach one of the statuses (or to be waiting for an approval when `approval` is true). */
  async wait(id: string, statuses: string[] = ['completed', 'failed', 'cancelled', 'limit_reached'], timeoutMs = 90_000) {
    const end = Date.now() + timeoutMs; let last: any;
    while (Date.now() < end) {
      last = await this.run(id);
      if (statuses.includes(last.status)) return last;
      await new Promise(r => setTimeout(r, 700));
    }
    throw new Error(`run ${id} did not reach ${statuses}: ${JSON.stringify(last)}`);
  }
  async approvals(): Promise<any[]> { const r = await this.get('/api/approvals'); expect(r.ok()).toBe(true); return r.json(); }
  async pendingBuild(ws: string): Promise<any | undefined> {
    return (await this.approvals()).find(a => a.tool === 'brain.build_agent' && a.status === 'pending' && JSON.parse(a.description).workspace_id === ws);
  }
  async decide(a: any, decision: 'approve' | 'deny' | 'request_changes', note?: string) {
    return this.post(`/api/approvals/${a.approval_id}`, { decision, revision: a.revision, ...(note ? { note } : {}) });
  }
  async upload(ws: string, file: { name: string; mimeType: string; buffer: Buffer }): Promise<string> {
    const r = await this.ctx.post(`${APP}/api/sessions/brain:${ws}/attachments`, { headers: this.h(), multipart: { files: file } });
    expect(r.status(), await r.text()).toBe(201);
    return (await r.json())[0].artifact_ref as string;
  }
  /** The client's side of "add a document": upload, tick it for the run that will read it, wait for the designer to read it. */
  async ingest(ws: string, file: { name: string; mimeType: string; buffer: Buffer }) {
    const ref = await this.upload(ws, file);
    const index = (await this.json(`/api/workspaces/${ws}/designer/knowledge`)).index as string;
    const run = await this.send(ws, 'I uploaded a document for my agent. Please read it.');
    const sel = await this.post('/api/knowledge/selections/documents', { index, run_id: run, artifact_id: ref });
    expect(sel.ok(), await sel.text()).toBe(true);
    await this.wait(run);
  }
  /** Many documents in a few designer runs (a bulk intake): every selection is issued for its run, the designer reads each once. One turn
   * reads a limited number of documents (the turn ends first), so the documents go in batches of 10. */
  async ingestMany(ws: string, files: { name: string; mimeType: string; buffer: Buffer }[], batch = 10, timeoutMs = 300_000) {
    const index = (await this.json(`/api/workspaces/${ws}/designer/knowledge`)).index as string;
    for (let at = 0; at < files.length; at += batch) {
      const refs: string[] = [];
      for (const file of files.slice(at, at + batch)) refs.push(await this.upload(ws, file));
      const run = await this.send(ws, 'I uploaded documents for my agent. Please read them.');
      for (const ref of refs) {
        const sel = await this.post('/api/knowledge/selections/documents', { index, run_id: run, artifact_id: ref });
        expect(sel.ok(), await sel.text()).toBe(true);
      }
      const done = await this.wait(run, ['completed', 'failed', 'cancelled', 'limit_reached'], timeoutMs);
      expect(done.status, `batch ${at / batch + 1} of the bulk intake`).toBe('completed');
    }
  }
  async review(ws: string) { return this.json(`/api/workspaces/${ws}/designer/review`); }
  async blueprint(ws: string) { return this.json(`/api/workspaces/${ws}/blueprint`); }
  /** design (one designer turn) and then ask for the build: the run waits for the client's one approval. */
  async design(ws: string, text = CAFE) { const id = await this.send(ws, text); await this.wait(id); return id; }
  async askBuild(ws: string, text = BUILD) {
    const id = await this.send(ws, text); await this.wait(id, ['waiting_approval', 'completed', 'failed']);
    return id;
  }
}

export class Gateway {
  constructor(private ctx: APIRequestContext) {}
  async set(config: Record<string, unknown>) { const r = await this.ctx.post(`${GATEWAY}/__e2e/config`, { data: config }); expect(r.ok()).toBe(true); }
  async release() { await this.ctx.post(`${GATEWAY}/__e2e/release`); }
  async reset() { await this.ctx.post(`${GATEWAY}/__e2e/reset`); }
  async recent(): Promise<{ kind: string; flow: string; step: string }[]> { return (await (await this.ctx.get(`${GATEWAY}/__e2e/state`)).json()).recent; }
}

/** Console errors and failed requests of one page, for the log-is-an-assertion rule. Known noise is named, never hidden. */
export type Finding = { kind: 'console' | 'http' | 'pageerror'; text: string };
export class Watch {
  findings: Finding[] = [];
  attach(page: Page) {
    page.on('console', m => { if (m.type() === 'error') this.findings.push({ kind: 'console', text: m.text().slice(0, 300) }); });
    page.on('pageerror', e => this.findings.push({ kind: 'pageerror', text: String(e).slice(0, 300) }));
    page.on('response', r => { if (r.status() >= 400) this.findings.push({ kind: 'http', text: `${r.status()} ${r.request().method()} ${new URL(r.url()).pathname}` }); });
  }
  /** Requests that fail on every page load in this build (reported as defects D-xx in the run report, not as failures of each test). */
  static known = [/^404 GET \/api\/admin\/tenants$/, /^(400|404) GET \/api\/workspaces\/ws_[0-9a-f]+\/files\/design\/proposed-spec\.json$/,
    /Failed to load resource/, /^(404|409) POST \/api\/workspaces\/ws_[0-9a-f]+\/composition\/build-card\/refresh$/];
  unexpected(): Finding[] { return this.findings.filter(f => !Watch.known.some(k => k.test(f.text))); }
}

export const test = base.extend<Fixtures & Options>({
  lang: ['en', { option: true }],
  text: async ({ lang }, use) => use({ cafe: lang === 'fa' ? CAFE_FA : CAFE, build: lang === 'fa' ? BUILD_FA : BUILD, isFa: lang === 'fa' }),
  // Two principals share the stack: the English projects are `owner`, the Persian ones `other`, so each stays under the per-principal
  // self-test task capacity (2) that a finished self-test does not release (defect in the report).
  api: async ({ playwright, lang }, use) => { const ctx = await playwright.request.newContext(); await use(new Api(ctx, lang === 'fa' ? OTHER : OWNER)); await ctx.dispose(); },
  gw: async ({ playwright }, use) => {
    const ctx = await playwright.request.newContext(); const gw = new Gateway(ctx);
    await gw.reset(); await use(gw); await gw.reset(); await ctx.dispose();
  },
  watch: async ({}, use, info) => {
    const w = new Watch(); await use(w);
    fs.mkdirSync(path.join(LOGS, 'findings'), { recursive: true });
    const file = path.join(LOGS, 'findings', `${info.project.name}__${info.titleSnapshot ?? info.title}`.replace(/[^\w.-]+/g, '_').slice(0, 150) + '.json');
    fs.writeFileSync(file, JSON.stringify(w.findings, null, 1));
  },
  signedIn: async ({ lang, watch }, use) => {
    await use(async (page: Page, token = lang === 'fa' ? OTHER : OWNER) => {
      await page.addInitScript(([t, l]) => {
        try { localStorage.setItem('agentogami_token', t); localStorage.setItem('agentogami_studio_language', l); } catch { /* none */ }
      }, [token, lang] as const);
      watch.attach(page);
    });
  },
  shot: async ({ page }, use, info) => {
    await use(async (name: string, target?: Page | Locator) => {
      const file = path.join(SCREENS, `${name}__${info.project.name}.png`);
      // a locator is shot whole, even when it is longer than the screen
      if (target && !('goto' in target)) await (target as Locator).screenshot({ path: file });
      else await ((target as Page | undefined) ?? page).screenshot({ path: file, fullPage: false });
      return file;
    });
  },
});
export { expect };
export type { Page, TestInfo };

/** Scroll an element into the middle of its scroll container and make sure it is on screen (a screenshot of a long card). */
export async function reveal(page: Page, locator: ReturnType<Page['locator']>) {
  await locator.scrollIntoViewIfNeeded();
  await page.waitForTimeout(250);
}

// ---- the product's own words, for assertions in either language (ui/src/i18n/messages) ----
// The catalogue is kept in part files per area (base, shell and Home, the Agent page, runs); a key lives in exactly one of them.
const part = (language: Lang, area: string): Record<string, string> =>
  JSON.parse(fs.readFileSync(path.join(__dirname, '../../ui/src/i18n/messages', area === '' ? `${language}.json` : `${area}.${language}.json`), 'utf8'));
const catalogue = (language: Lang) => Object.assign({}, ...['', 'shell', 'agent', 'run', 'redesign'].map(area => part(language, area))) as Record<string, string>;
const MESSAGES: Record<Lang, Record<string, string>> = { en: catalogue('en'), fa: catalogue('fa') };
export function msg(lang: Lang, key: string, vars: Record<string, string | number> = {}): string {
  const template = MESSAGES[lang][key] ?? MESSAGES.en[key] ?? key;
  return template.replace(/\{(\w+)\}/g, (whole, name: string) => name in vars
    ? (typeof vars[name] === 'number' ? new Intl.NumberFormat(lang).format(vars[name] as number) : String(vars[name])) : whole);
}

/** The visible text of the page's main content. */
export async function visibleText(page: Page): Promise<string> { return page.locator('body').innerText(); }

/** Raw identifiers a person must never read (05.24): workspace and run ids, approval ids, hashes. */
export const RAW_ID_PATTERNS: [string, RegExp][] = [
  ['workspace id', /\bws_[0-9a-f]{12}\b/], ['run id', /\brun_[0-9a-f]{32}\b/], ['64-hex hash', /\b[0-9a-f]{64}\b/],
  ['32-hex id', /\b[0-9a-f]{32}\b/], ['sha256 prefix', /sha256:/], ['agent id', /\bagent_ws_/],
];
export function rawIds(text: string): string[] {
  return RAW_ID_PATTERNS.filter(([, re]) => re.test(text)).map(([name, re]) => `${name}: ${(text.match(re) ?? [''])[0].slice(0, 40)}`);
}

/** The design page has two panes on a phone (Chat, Agent): make sure the named one is showing. */
/** The language the page is shown in: the app root carries `lang` (the Persian Studio is `fa`, an English or unscoped page is not). */
export async function pageLang(page: Page): Promise<Lang> {
  return (await page.locator('.app-shell').first().getAttribute('lang').catch(() => null)) === 'fa' ? 'fa' : 'en';
}
export async function pane(page: Page, which: 'chat' | 'agent') {
  const tabs = page.getByRole('tablist', { name: 'Design view' });      // a region name is a stable English hook in both languages
  if (await tabs.isVisible().catch(() => false)) {
    const language = await pageLang(page);
    await tabs.getByRole('tab', { name: msg(language, which === 'chat' ? 'studio.paneChat' : 'studio.paneAgent'), exact: true }).click();
    await page.waitForTimeout(250);
  }
}

export const isPhone = (info: TestInfo) => info.project.name.startsWith('phone');

/** A small markdown document the cafe "uploads"; its name carries the language of the run. */
export function cafeDocument(lang: Lang, name?: string) {
  const fileName = name ?? (lang === 'fa' ? 'منوی-کافه.md' : 'blue-door-faq.md');
  const body = lang === 'fa'
    ? '# پرسش‌های متداول کافه در آبی\n\nساعت کاری: هر روز از ۸ صبح تا ۸ شب.\n\nارسال: تا ۵ کیلومتر رایگان است.\n\nبازگرداندن: کیک قابل بازگشت نیست، اما اگر آسیب دیده باشد جایگزین می‌شود.\n'
    : '# Blue Door Cafe FAQ\n\nWe open at 8am every day and close at 8pm.\n\nDelivery is free within 5 km.\n\nCakes cannot be returned, but we replace a damaged one.\n';
  return { name: fileName, mimeType: 'text/markdown', buffer: Buffer.from(body, 'utf8') };
}

/** One long journey made of independent steps: a step that fails is recorded (with its soft-assertion failures) and the next one still
 * runs, so a single defect never hides the rest. The result of every step is written to `$LOGS/journey/<project>.json`. */
export type StepResult = { step: string; status: 'PASS' | 'FAIL'; error?: string; soft?: string[]; screens?: string[] };
export class Journey {
  results: StepResult[] = [];
  constructor(private info: TestInfo, private page: () => Page) {}
  async step(name: string, fn: () => Promise<void>) {
    const before = this.info.errors.length;
    let error: string | undefined;
    try { await test.step(name, fn); } catch (e) { error = String((e as Error).message ?? e).split('\n').slice(0, 5).join(' | '); }
    const soft = this.info.errors.slice(before).map(e => String(e.message ?? '').split('\n').filter(Boolean).slice(0, 4).join(' | '));
    if (error) {
      try { await this.page().screenshot({ path: path.join(SCREENS, `FAIL-${name.slice(0, 40).replace(/[^\w]+/g, '_')}__${this.info.project.name}.png`) }); } catch { /* page gone */ }
    }
    this.results.push({ step: name, status: error || soft.length ? 'FAIL' : 'PASS', ...(error ? { error } : {}), ...(soft.length ? { soft } : {}) });
    if (error) expect.soft(error, `step failed: ${name}`).toBeUndefined();
  }
  write() {
    fs.mkdirSync(path.join(LOGS, 'journey'), { recursive: true });
    fs.writeFileSync(path.join(LOGS, 'journey', `${this.info.project.name}.json`), JSON.stringify(this.results, null, 1));
  }
}

/** A card taller than the pane that scrolls it: its top and its bottom, as two screenshots. */
export async function shotTall(shot: (name: string, target?: Page | Locator) => Promise<string>, name: string, el: Locator) {
  await el.evaluate(n => n.scrollIntoView({ block: 'start' })); await el.page().waitForTimeout(250);
  await shot(`${name}-top`);
  await el.evaluate(n => n.scrollIntoView({ block: 'end' })); await el.page().waitForTimeout(250);
  await shot(`${name}-bottom`);
}

/** Type a message to the designer and send it with the Send button once the composer is ready (right after a reply settles the composer
 * is inert for a moment while the saved conversation is read again; Enter pressed then is silently dropped, see the report). */
export async function sendChat(page: Page, text: string, how: 'button' | 'enter' = 'button', timeoutMs = 30_000): Promise<number> {
  const box = page.getByLabel('Message your designer');
  await box.fill(text);
  const send = page.locator('form').filter({ has: box }).getByRole('button', { name: msg(await pageLang(page), 'studio.send'), exact: true });
  const started = Date.now();
  await expect(send).toBeEnabled({ timeout: timeoutMs });
  const waited = Date.now() - started;                         // how long Send stayed off while the saved conversation was read again
  if (how === 'enter') await box.press('Enter'); else await send.click();
  return waited;
}

/** A workspace with a designed draft and a build card waiting for the client's one approval (made through the API). */
export async function pendingCard(api: Api, text = CAFE, build = BUILD) {
  const ws = await api.createWorkspace();
  await api.design(ws, text);
  await api.askBuild(ws, build);
  const approval = await api.pendingBuild(ws);
  expect(approval, 'a build card is waiting').toBeTruthy();
  return { ws, approval };
}
export const only = (info: TestInfo, ...projects: string[]) => test.skip(!projects.includes(info.project.name), `runs on ${projects.join(', ')}`);

/** Cut and restore the browser's way to the app by stopping and starting THIS stack's nginx (project e2e-a only): a real dropped connection,
 * which a browser-level "offline" switch does not give for a stream that is already open. */
import { execFileSync } from 'node:child_process';
export const ui = (action: 'stop' | 'start') => { execFileSync('docker', [action, 'e2e-a-ui-1'], { stdio: 'ignore' }); };
