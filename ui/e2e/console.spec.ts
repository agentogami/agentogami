import { expect, test, type Page, type Request, type Route } from '@playwright/test';
import * as data from './console-fixtures';

// Docker feature step 6: the agent appliance owner's console (src/console/, served at /console), with the host answered at
// the network edge in the shapes it sends (console-fixtures.ts). The journeys the step's proof names: the first run, a
// failed key test, a conversation from the chat, an approval and the backups, each refusal checked too; then every screen in
// light and dark at 1440 and 390 px, in English and in Persian. The real appliance runs the same journeys in its image check
// (deploy/appliance/check.sh, case console-browser).

const SETUP_CODE = 'ABCD-EFGH-JKMN';
const PASSPHRASE = 'the appliance owner pass';
const shots = '../build/appliance-console-evidence/screens';
const routes = ['', 'conversations', 'usage', 'models', 'tools', 'quality', 'flags', 'knowledge', 'channels', 'system', 'settings'];

type Write = { method: string; path: string; body: unknown; origin: string | undefined };
type Host = { state: { set_up: boolean; signed_in: boolean }; writes: Write[]; errors: string[]; reads: string[];
  answer: Partial<Record<string, (route: Route, request: Request) => Promise<void> | void>> };

/** The appliance at the network edge: the owner routes, the console's reads and the staff reads, refusing every read while
 * signed out (as the host does: 401). `answer` replaces one route's answer by its path. */
async function appliance(page: Page, state = { set_up: true, signed_in: true }): Promise<Host> {
  const host: Host = { state, writes: [], errors: [], reads: [], answer: {} };
  page.on('pageerror', error => host.errors.push(error.message));
  page.on('console', message => {
    // A refused request the journey asks for is the browser's own log line, not a page error.
    if (message.type() === 'error' && !/Failed to load resource/.test(message.text())) host.errors.push(message.text());
  });
  await page.clock.install({ time: new Date(data.NOW) });
  await page.route(url => url.pathname.startsWith('/api/'), async (route, request) => {
    const url = new URL(request.url());
    const path = url.pathname;
    const body = request.postData() ? JSON.parse(request.postData()!) : undefined;
    if (request.method() !== 'GET') host.writes.push({ method: request.method(), path, body, origin: request.headers().origin });
    else host.reads.push(path + url.search);
    const custom = host.answer[path];
    if (custom) return custom(route, request);
    if (path === '/api/owner/state') return route.fulfill({ json: { ...host.state, product: 'agentogami' } });
    if (path === '/api/owner/setup') {
      if (body.code !== SETUP_CODE) return route.fulfill({ status: 401, json: { detail: 'the setup code is wrong or already used' } });
      host.state = { set_up: true, signed_in: true };
      return route.fulfill({ status: 201, json: host.state });
    }
    if (path === '/api/owner/login') {
      if (body.passphrase !== PASSPHRASE) return route.fulfill({ status: 401, json: { detail: 'wrong passphrase' } });
      host.state = { set_up: true, signed_in: true };
      return route.fulfill({ json: { signed_in: true } });
    }
    if (!host.state.signed_in) return route.fulfill({ status: 401, json: { detail: 'sign in as the owner first' } });
    if (path === '/api/owner/logout') { host.state = { ...host.state, signed_in: false }; return route.fulfill({ status: 204 }); }
    const days = Number(url.searchParams.get('days') ?? 7);
    const reads: Record<string, () => unknown> = {
      '/api/owner/console/overview': data.overview, '/api/owner/console/usage': () => data.usage(days), '/api/owner/console/tools': data.tools,
      '/api/owner/console/knowledge': data.knowledge, '/api/owner/console/quality': () => data.quality(days),
      '/api/owner/console/channels': data.channels, '/api/owner/console/system': data.system, '/api/owner/models': data.models,
      '/api/owner/keys': data.keys, '/api/conversations': data.conversations, '/api/approvals': data.approvals,
      '/api/owner/console/flags': data.flags,
    };
    if (request.method() === 'GET' && reads[path]) return route.fulfill({ json: reads[path]() });
    if (path === '/api/owner/console/events') return route.fulfill({ status: 200, contentType: 'text/event-stream', body: ': connected\n\n' });
    if (path.startsWith('/api/owner/console/runs/')) return route.fulfill({ json: data.run(path.split('/').pop()!) });
    if (path.startsWith('/api/conversations/')) return route.fulfill({ json: data.conversation(path.split('/').pop()!) });
    return route.fulfill({ status: 404, json: { detail: 'not here' } });
  });
  return host;
}

test('first run: the setup code from the log, a passphrase twice, then the overview', async ({ page }) => {
  const host = await appliance(page, { set_up: false, signed_in: false });
  await page.goto('/console');
  await expect(page.getByRole('heading', { name: 'Set up your console' })).toBeVisible();
  await expect(page.getByText('docker logs')).toBeVisible();
  const code = page.getByLabel('Setup code');
  const pass = page.getByLabel('Passphrase', { exact: true });
  const again = page.getByLabel('Passphrase again');
  // Refusals first: a short passphrase and two different ones never reach the host; a wrong code is the host's refusal.
  await code.fill(SETUP_CODE); await pass.fill('too short'); await again.fill('too short');
  await page.getByRole('button', { name: 'Set up console' }).click();
  await expect(page.getByRole('alert')).toHaveText('Use at least 12 characters.');
  await pass.fill(PASSPHRASE); await again.fill(PASSPHRASE + '!');
  await page.getByRole('button', { name: 'Set up console' }).click();
  await expect(page.getByRole('alert')).toContainText('The two passphrases are different');
  expect(host.writes).toEqual([]);
  await code.fill('WRNG-CODE-0000'); await again.fill(PASSPHRASE);
  await page.getByRole('button', { name: 'Set up console' }).click();
  await expect(page.getByRole('alert')).toContainText('That code is wrong or already used');
  await code.fill(SETUP_CODE);
  await page.getByRole('button', { name: 'Set up console' }).click();
  await expect(page.getByRole('heading', { level: 1, name: 'Overview' })).toBeVisible();
  expect(host.writes.map(write => [write.path, write.body])).toEqual([
    ['/api/owner/setup', { code: 'WRNG-CODE-0000', passphrase: PASSPHRASE }], ['/api/owner/setup', { code: SETUP_CODE, passphrase: PASSPHRASE }]]);
  expect(new Set(host.writes.map(write => write.origin))).toEqual(new Set([new URL(page.url()).origin]));  // the host's same-origin rule
  await expect(page.locator('.oc-lead')).toContainText('64 conversations');
  await expect(page.getByRole('link', { name: '2 approvals' })).toHaveAttribute('href', '/console/tools');
  await expect(page.locator('.oc-needs')).toContainText('1 change with an unknown result');
  await expect(page.locator('.oc-feed')).toContainText('Cited bakery-faq.md');
  expect(host.errors).toEqual([]);
});

test('a refused proxy says so, and a session that ends shows the sign-in again', async ({ page }) => {
  const host = await appliance(page, { set_up: true, signed_in: false });
  host.answer['/api/owner/login'] = route => route.fulfill({ status: 403, json: { detail: 'cross-site request refused' } });
  await page.goto('/console/usage');
  await page.getByLabel('Passphrase').fill(PASSPHRASE);
  await page.getByRole('button', { name: 'Sign in' }).click();
  await expect(page.getByRole('alert')).toContainText('pass the original Host header');
  delete host.answer['/api/owner/login'];
  await page.getByLabel('Passphrase').fill('not the passphrase');
  await page.getByRole('button', { name: 'Sign in' }).click();
  await expect(page.getByRole('alert')).toHaveText('That passphrase is not right.');
  await page.getByLabel('Passphrase').fill(PASSPHRASE);
  await page.getByRole('button', { name: 'Sign in' }).click();
  await expect(page.getByRole('heading', { level: 1, name: 'Usage and cost' })).toBeVisible();  // the page asked for, after sign-in
  host.state = { set_up: true, signed_in: false };  // the session ended (another browser changed the passphrase)
  await page.getByRole('button', { name: '30 days' }).click();
  await expect(page.getByRole('heading', { name: 'Sign in' })).toBeVisible();
  expect(host.errors).toEqual([]);
});

test('the roles still on a provider with no key here are named, and the banner goes once none is', async ({ page }) => {
  // , the supervisor closed the agent's own anthropic and openrouter (no key on this server), so their calls
  // stop inside the container. The banner names the roles still on them, asks for a move only of a role this screen can
  // move (not the knowledge search), and a role moved to a key of the owner's own leaves it; a role's row says so in
  // words instead of showing the closed address.
  const host = await appliance(page);
  const shipped = data.models().roles;
  const closed = (roles: Record<string, string | null>) => (route: Route) => route.fulfill({ json: { ...data.models(), roles,
    keyless: ['anthropic', 'openrouter'],
    providers: data.models().providers.map(item => item.name === 'anthropic' ? { ...item, base_url: 'http://127.0.0.1:9' } : item) } });
  host.answer['/api/owner/models'] = closed(shipped);
  await page.goto('/console/models');
  const banner = page.getByRole('status').filter({ hasText: 'no key on this server' });
  await expect(banner).toHaveText('This role has no key on this server: Answers (anthropic). Its calls stop here and are never '
    + 'sent. Add a key of your own below, then move the role to it. Knowledge search (openrouter) has no key on this server, '
    + 'and this screen cannot move it: it stays off until this server has the key of the provider it was shipped with.');
  const main = page.getByRole('table').getByRole('row').filter({ hasText: 'anthropic:claude-sonnet-5-5' });
  await expect(main).toContainText('no key on this server, so nothing is sent');
  await expect(main).not.toContainText('127.0.0.1:9');

  host.answer['/api/owner/models'] = closed({ ...shipped, main: 'owner-openai:gpt-5-mini' });   // the owner moved Answers
  await page.reload();
  await expect(banner).toHaveText('Knowledge search (openrouter) has no key on this server, and this screen cannot move it: '
    + 'it stays off until this server has the key of the provider it was shipped with.');

  host.answer['/api/owner/models'] = closed({ main: 'owner-openai:gpt-5-mini', summarizer: 'owner-openai:gpt-5-mini' });
  await page.reload();
  await expect(page.getByRole('table').getByRole('row').filter({ hasText: 'owner-openai:gpt-5-mini' }).first()).toBeVisible();
  await expect(banner).toHaveCount(0);   // nothing waits: the two closed providers are named by no role
  expect(host.errors).toEqual([]);
});

for (const [theme, width, language] of [['dark', 1440, 'en'], ['light', 1440, 'en'], ['dark', 390, 'en'], ['light', 390, 'en'],
  ['light', 390, 'fa']] as const) {
  test(`the no-key banner, ${theme}, ${width} px, ${language}: no sideways scroll, every word filled`, async ({ page }) => {
    await page.setViewportSize({ width, height: 900 });
    await page.addInitScript(([value, lang]) => { localStorage.setItem('agentogami_theme', value); localStorage.setItem('agentogami_studio_language', lang); },
      [theme, language] as const);
    const host = await appliance(page);
    host.answer['/api/owner/models'] = route => route.fulfill({ json: { ...data.models(), keyless: ['anthropic', 'openrouter'] } });
    await page.goto('/console/models');
    await expect(page.locator('html')).toHaveAttribute('data-theme', theme);
    const banner = page.locator('.oc-banner--warning').filter({ hasText: 'anthropic' });
    await expect(banner).toBeVisible();
    await expect(banner).toContainText('openrouter');
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true);
    const text = await banner.innerText();
    expect(text).not.toMatch(/owner\.[a-z]/);
    expect(text).not.toMatch(/\{\w+\}/);
    await page.screenshot({ path: `${shots}/models-keyless-${theme}-${width}-${language}.png`, fullPage: true });
    expect(host.errors).toEqual([]);
  });
}

test('the knowledge search moves only to the same model, on an OpenAI-compatible key of your own', async ({ page }) => {
  // the knowledge index records the model by its name, so the knowledge search moves only to the model it embeds
  // with now (OpenRouter's name for it here); its window and prices are the agent's own, and the form asks for neither.
  // The form opens on Answers with the OpenAI key; choosing the knowledge search moves the provider to OpenRouter.
  const host = await appliance(page);
  host.answer['/api/owner/models'] = route => route.fulfill({ json: { ...data.models(), changeable_roles: ['embedding', 'main', 'summarizer'],
    catalog: data.models().catalog.map(item => item.id === 'openrouter'
      ? { ...item, key_set: true, key_hint: 'r7Qa', key_address: 'https://openrouter.ai/api/v1' } : item) } });
  let sent: unknown = null;
  host.answer['/api/owner/models/roles/embedding'] = async (route, request) => {
    sent = request.postDataJSON();
    await route.fulfill({ status: 202, json: { role: 'embedding', model: 'owner-openrouter:openai/text-embedding-3-small',
      restarting: true, tested_with_agent: true } });
  };
  await page.goto('/console/models');
  const form = page.locator('form.oc-form-grid');
  await expect(form.getByLabel('Job')).toHaveValue('main');    // Answers first, as before
  await form.getByLabel('Job').selectOption('embedding');
  // Only the provider that calls the model by this name (OpenRouter's vendor/model) and the owner's own server.
  await expect(form.getByLabel('Provider').locator('option')).toHaveText(['OpenRouter', 'Another OpenAI-compatible API']);
  await expect(form.getByLabel('Provider')).toHaveValue('openrouter');
  const name = form.getByLabel('Model', { exact: true });
  await expect(name).toHaveValue('openai/text-embedding-3-small');
  await expect(name).toHaveAttribute('readonly', '');
  await expect(form.getByLabel('Context window (tokens)')).toHaveCount(0);
  await expect(form).toContainText('The knowledge search moves only to the model it uses now, openai/text-embedding-3-small');
  await form.getByRole('button', { name: 'Switch model' }).click();
  await expect.poll(() => sent).toEqual({ provider: 'openrouter', model: 'openai/text-embedding-3-small' });
  expect(host.errors).toEqual([]);
});

test('a failed key test shows the step that failed and why, and saves nothing', async ({ page }) => {
  const host = await appliance(page);
  host.answer['/api/owner/models/test'] = route => route.fulfill({ json: { ok: false, steps: [
    { step: 'reach', ok: true, outcome: 'ok', status: 200 }, { step: 'key', ok: false, outcome: 'key_refused', status: 401 }] } });
  await page.goto('/console/models');
  const card = page.locator('.oc-provider').filter({ hasText: 'Anthropic (Claude)' });
  await card.getByRole('button', { name: 'Add key' }).click();
  const key = card.getByLabel('API key');
  await expect(key).toHaveAttribute('type', 'password');
  await key.fill('sk-ant-not-a-real-key-000000');
  await card.getByText('Test this key').click();
  await card.getByRole('button', { name: 'Test key' }).click();
  const steps = card.locator('.oc-probe');
  await expect(steps.locator('li.is-ok')).toContainText('Reach the provider');
  await expect(steps.locator('li.is-bad')).toContainText('Check the key');
  await expect(steps.locator('li.is-bad')).toContainText('The provider refused this key (401)');
  expect(host.writes.map(write => [write.method, write.path, write.body])).toEqual([
    ['POST', '/api/owner/models/test', { provider: 'anthropic', key: 'sk-ant-not-a-real-key-000000', live: false }]]);
  // A key in use cannot be removed: the host's 409 is said in words.
  host.answer['/api/owner/models/keys/openai'] = route => route.fulfill({ status: 409, json: { detail: 'in use' } });
  await page.locator('.oc-provider').filter({ hasText: 'OpenAI' }).first().getByRole('button', { name: 'Remove key' }).click();
  await expect(page.getByText('A model in use needs this key')).toBeVisible();
  expect(host.errors).toEqual([]);
});

test('a live key test is asked as a role and says how fast the model answered', async ({ page }) => {
  const host = await appliance(page);
  host.answer['/api/owner/models/test'] = route => route.fulfill({ json: { ok: true, steps: [
    { step: 'reach', ok: true, outcome: 'ok', status: null }, { step: 'key', ok: true, outcome: 'ok', status: 200 },
    { step: 'live', ok: true, outcome: 'ok', status: 200, first_word_ms: 1200, total_ms: 3400, delivery: 'stream',
      thinking: 'low', thinking_outcome: 'accepted' }] } });
  await page.goto('/console/models');
  const card = page.locator('.oc-provider').filter({ hasText: 'Anthropic (Claude)' });
  await card.getByRole('button', { name: 'Add key' }).click();
  await card.getByLabel('API key').fill('sk-ant-not-a-real-key-000000');
  await card.getByText('Test this key').click();
  await card.getByLabel('Model to try').fill('claude-sonnet-5-5');
  await card.getByLabel(/Also ask the model/).check();
  await card.getByLabel('Ask as').selectOption('summarizer');
  await card.getByRole('button', { name: 'Test key' }).click();
  await expect(card.locator('.oc-probe li.is-ok').last()).toContainText(
    'First word after 1.2s, whole answer 3.4s; the words streamed in. Thinking: low, accepted.');
  expect(host.writes.map(write => write.body)).toEqual([
    { provider: 'anthropic', key: 'sk-ant-not-a-real-key-000000', model: 'claude-sonnet-5-5', live: true, role: 'summarizer' }]);
  expect(host.errors).toEqual([]);
});

for (const [width, language] of [[1280, 'en'], [1280, 'fa'], [390, 'en'], [390, 'fa']] as const) {
  test(`the live key test's timing line, ${width} px, ${language}: no sideways scroll, every word filled`, async ({ page }) => {
    await page.setViewportSize({ width, height: 900 });
    await page.addInitScript(lang => localStorage.setItem('agentogami_studio_language', lang), language);
    const host = await appliance(page);
    host.answer['/api/owner/models/test'] = route => route.fulfill({ json: { ok: true, steps: [
      { step: 'reach', ok: true, outcome: 'ok', status: null }, { step: 'key', ok: true, outcome: 'ok', status: 200 },
      { step: 'live', ok: true, outcome: 'ok', status: 200, first_word_ms: 9800, total_ms: 9850, delivery: 'burst' }] } });
    await page.goto('/console/models');
    const card = page.locator('.oc-provider').filter({ hasText: 'OpenAI' }).first();
    await card.locator('summary').click();
    await card.getByRole('checkbox').check();
    await card.getByRole('combobox').selectOption('main');
    await card.getByRole('button').last().click();
    const live = card.locator('.oc-probe li').last();
    await expect(live).toContainText(language === 'en'
      ? 'First word after 9.8s, whole answer 9.9s; the words came only at the end, in one burst. Thinking: the provider\'s default'
      : 'نخستین واژه');
    const text = await live.innerText();
    expect(text).not.toMatch(/owner\.[a-z]/);
    expect(text).not.toMatch(/\{\w+\}/);
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true);
    await card.screenshot({ path: `${shots}/models-probe-timing-${width}-${language}.png` });
    expect(host.errors).toEqual([]);
  });
}

test('a conversation from the chat: its turns, the person\'s comment and each step', async ({ page }) => {
  const host = await appliance(page);
  await page.goto('/console/conversations');
  await expect(page).toHaveURL(/\/console\/conversations\/cv_widget_1$/);  // a wide screen opens the newest at once
  const pane = page.getByRole('region', { name: 'The conversation' });
  await expect(pane.locator('.oc-bubble--person').first()).toHaveText('آیا نان سنگک دارید؟');
  await expect(pane.locator('.oc-bubble--person').first()).toHaveAttribute('dir', 'auto');
  await expect(pane.locator('.oc-quote')).toContainText('It did not tell me how to order a cake.');
  await pane.getByRole('button', { name: 'Show steps' }).first().click();
  const timeline = pane.locator('.oc-timeline').first();
  await expect(timeline).toContainText('Used search_knowledge');
  await expect(timeline).toContainText('Cited a source');
  await expect(timeline).toContainText('Asked the model');
  await expect(timeline).toContainText('Answered');
  await page.getByRole('button', { name: 'Not helpful' }).click();
  await expect.poll(() => host.reads.some(read => read.startsWith('/api/conversations?feedback=down'))).toBe(true);
  expect(host.writes).toEqual([]);
  expect(host.errors).toEqual([]);
});

test('a call this server has nothing to run on reads "Not available here", and a refused call still reads "Not allowed"', async ({ page }) => {
  const host = await appliance(page);
  const said = 'Not available here: this installation has no execution backend for this tool, so nothing ran.';
  const base = data.overview().recent_events[0];
  const denied = (seq: number, facts: Record<string, unknown>) => ({ ...base, type: 'tool.denied', run_id: 'run_denied', seq, facts });
  const events = [denied(91, { tool: 'run_code', reason: said, counted: false }),
    denied(92, { tool: 'delete_account', reason: 'This tool is not available in this run.' })];
  host.answer['/api/owner/console/overview'] = route => route.fulfill({ json: { ...data.overview(), recent_events: events } });
  await page.goto('/console');
  const feed = page.locator('.oc-feed');
  await expect(feed).toContainText('Not available here: run_code');
  await expect(feed).toContainText('Not allowed: delete_account');
  await expect(feed).not.toContainText('Not allowed: run_code');
  const opened = 'run_40';
  host.answer[`/api/owner/console/runs/${opened}`] = route => route.fulfill({ json: { ...data.run(opened), events } });
  await page.goto('/console/conversations/cv_widget_1');
  const pane = page.getByRole('region', { name: 'The conversation' });
  await pane.getByRole('button', { name: 'Show steps' }).first().click();
  const timeline = pane.locator('.oc-timeline').first();
  await expect(timeline).toContainText('Not available here: run_code');
  await expect(timeline).toContainText(said);
  await expect(timeline).toContainText('Not allowed to use delete_account');
  expect(host.errors).toEqual([]);
});

test('the owner flags an answer with the right answer, reads the Flags and takes the file for Agentogami', async ({ page }) => {
  // the flag is the owner's own change (the page's Origin), the right answer is what was typed; the Flags screen shows
  // what the file holds and says the personal data is gone; the file is a download from this server, nothing is sent anywhere.
  const host = await appliance(page);
  host.answer['/api/owner/console/flag'] = route => route.fulfill({ status: 201, json: { status: 'flagged', run_id: 'run_41', raised: true } });
  await page.goto('/console/conversations/cv_widget_1');
  const pane = page.getByRole('region', { name: 'The conversation' });
  await pane.getByRole('button', { name: 'Flag this answer' }).nth(1).click();
  await pane.getByLabel('The right answer (optional)').fill('Yes: order at least two days ahead on the order page or at the counter.');
  await page.screenshot({ path: `${shots}/flag-form-dark-1440.png`, fullPage: true });
  await pane.getByRole('button', { name: 'Flag answer' }).click();
  await expect(pane.getByLabel('The right answer (optional)')).toHaveCount(0);
  expect(host.writes.map(write => [write.method, write.path, write.body])).toEqual([['POST', '/api/owner/console/flag',
    { run_id: 'run_41', right_answer: 'Yes: order at least two days ahead on the order page or at the counter.' }]]);
  expect(host.writes[0].origin).toBe(new URL(page.url()).origin);
  await page.getByRole('link', { name: 'Flags' }).first().click();
  await expect(page.getByRole('heading', { level: 1, name: 'Flags' })).toBeVisible();
  await expect(page.getByText('Names, emails and phone numbers removed.')).toBeVisible();
  await expect(page.getByRole('link', { name: 'Export for Agentogami' })).toHaveAttribute('href', '/api/owner/console/flags.jsonl');
  await expect(page.locator('.oc-flag-item')).toHaveCount(2);
  await expect(page.locator('.oc-quote--right')).toContainText('two days ahead');
  await expect(page.getByText('1 with your right answer')).toBeVisible();
  await page.screenshot({ path: `${shots}/flags-dark-1440.png`, fullPage: true });
  expect(host.errors).toEqual([]);
});

test('an approval: approving allows that one change; an expired one and another role\'s are shown but not decidable', async ({ page }) => {
  const host = await appliance(page);
  host.answer['/api/approvals/apr_1'] = route => route.fulfill({ json: { approval_id: 'apr_1', status: 'approved' } });
  await page.goto('/console/tools');
  const cards = page.locator('.oc-approval');
  await expect(cards).toHaveCount(3);  // the console's own two lists, which `/api/approvals` cannot show in full
  const first = cards.filter({ hasText: 'pickup Friday' });
  // An approval nobody answered in time: the host leaves it out of /api/approvals (and the scanner flips its status a
  // few seconds later), so it would be invisible if the screen rendered that list. It has a panel of its own.
  const expired = cards.filter({ hasText: 'Expired' });
  await expect(expired.getByText('Nobody decided in time')).toBeVisible();
  await expect(expired.getByRole('button')).toHaveCount(0);
  await expect(page.getByRole('heading', { name: 'Ran out of time in the last 24 hours' })).toBeVisible();
  // One this role may not decide: shown among those waiting, with no buttons and the reason.
  const other = cards.filter({ hasText: 'refund_order' });
  await expect(other.getByText('Your role may not decide this one.')).toBeVisible();
  await expect(other.getByRole('button')).toHaveCount(0);
  await expect(cards.getByText('Your role may not decide this one.')).toHaveCount(1);  // only the one not in that list
  await expect(other.getByRole('button')).toHaveCount(0);
  await first.getByRole('button', { name: 'Approve change' }).click();
  await expect(first.getByRole('status')).toHaveText('Change approved. The agent goes on.');
  expect(host.writes.map(write => [write.path, write.body])).toEqual([['/api/approvals/apr_1', { decision: 'approve', revision: 3 }]]);
  await expect(page.locator('.oc-need--bad')).toContainText('create_order: no answer came back');
  await expect(page.getByRole('table')).toContainText('result unknown');
  // A decision on a request that changed meanwhile is the host's 409: the owner is told, nothing is assumed.
  host.answer['/api/approvals'] = route => route.fulfill({ json: data.approvals().map(item => ({ ...item, revision: item.revision + 1 })) });  // decided or changed meanwhile
  host.answer['/api/approvals/apr_1'] = route => route.fulfill({ status: 409, json: { detail: 'conflict' } });
  await page.reload();
  await page.locator('.oc-approval').filter({ hasText: 'pickup Friday' }).getByRole('button', { name: 'Deny' }).click();
  await expect(page.locator('.oc-approval').filter({ hasText: 'pickup Friday' }).getByRole('status')).toContainText('changed or was already decided');
  expect(host.writes.at(-1)).toMatchObject({ path: '/api/approvals/apr_1', body: { decision: 'deny', revision: 4 } });
  expect(host.errors).toEqual([]);
});

test('while the decision list is still loading, no card claims the owner may not decide it', async ({ page }) => {
  const host = await appliance(page);
  let release = () => {};
  const waited = new Promise<void>(resolve => { release = resolve; });
  host.answer['/api/approvals'] = async route => { await waited; return route.fulfill({ json: data.approvals() }); };
  await page.goto('/console/tools');
  await expect(page.locator('.oc-approval')).toHaveCount(3);  // the console's own read is already in
  await expect(page.getByText('Your role may not decide this one.')).toHaveCount(0);
  await expect(page.getByRole('button', { name: 'Approve change' })).toHaveCount(0);
  release();
  await expect(page.getByRole('button', { name: 'Approve change' })).toHaveCount(1);
  await expect(page.getByText('Your role may not decide this one.')).toHaveCount(1);
  expect(host.writes).toEqual([]);
  expect(host.errors).toEqual([]);
});

test('when the decision list cannot be read, the cards say so instead of pulsing or guessing', async ({ page }) => {
  const host = await appliance(page);
  host.answer['/api/approvals'] = route => route.fulfill({ status: 500, json: { detail: 'no' } });
  await page.goto('/console/tools');
  await expect(page.locator('.oc-approval')).toHaveCount(3);
  await expect(page.getByText('The approvals could not be loaded.')).toHaveCount(2, { timeout: 15_000 });  // the two still waiting, after the query's retries
  await expect(page.getByText('Your role may not decide this one.')).toHaveCount(0);
  await expect(page.getByRole('button', { name: 'Approve change' })).toHaveCount(0);
  await expect(page.locator('.oc-skeleton')).toHaveCount(0);
  expect(host.errors).toEqual([]);
});

test('the overview counts the approvals that ran out of time, and the shell with them', async ({ page }) => {
  const host = await appliance(page);
  await page.goto('/console');
  await expect(page.locator('.oc-needs')).toContainText('1 approval ran out of time');
  await expect(page.locator('.oc-nav-count').first()).toHaveText('4');  // 2 waiting + 1 expired + 1 unknown write
  await expect(page.getByLabel('4 items need you').first()).toBeVisible();
  host.answer['/api/owner/console/overview'] = route => route.fulfill({ json: { ...data.overview(),
    needs_you: { approvals_waiting: 0, approvals_expired: 0, unknown_writes: 0, failed_runs: 0, limit_reached_runs: 0 } } });
  await page.reload();
  await expect(page.getByText('Nothing needs you right now.')).toBeVisible();
  await expect(page.locator('.oc-nav-count')).toHaveCount(0);
  expect(host.errors).toEqual([]);
});

test('the live feed shows an event once, even when the overview refreshes behind it', async ({ page }) => {
  const host = await appliance(page);
  const frame = (seq: number) => `event: event\ndata: ${JSON.stringify({ ...data.overview().recent_events[0], seq })}\n\n`;
  let streams = 0;
  host.answer['/api/owner/console/events'] = route => {
    streams += 1;
    return route.fulfill({ status: 200, contentType: 'text/event-stream', body: `: connected\n\n${frame(90)}${frame(90)}` });
  };
  await page.goto('/console');
  await expect(page.locator('.oc-feed > li')).toHaveCount(data.overview().recent_events.length + 1);  // the pushed event, once
  // The overview refreshes every 15 s with a newer cursor; the stream must stay the one that is open.
  host.answer['/api/owner/console/overview'] = route => route.fulfill({ json: { ...data.overview(), events_cursor: 'cursor-2' } });
  await page.clock.fastForward(40_000);
  await expect.poll(() => host.reads.filter(read => read.startsWith('/api/owner/console/overview')).length).toBeGreaterThan(1);
  await expect(page.locator('.oc-feed > li')).toHaveCount(data.overview().recent_events.length + 1);
  expect(host.reads.filter(read => read.startsWith('/api/owner/console/events')).map(read => new URL(read, 'http://x').searchParams.get('after')))
    .not.toContain('cursor-2');  // a reconnection of the open stream is fine; reopening at a cursor behind it is not
  expect(streams, 'the stream was reopened').toBe(1);
  expect(host.errors).toEqual([]);
});

test('the system screen: health, storage and the backups of both kinds', async ({ page }) => {
  const host = await appliance(page);
  await page.goto('/console/system');
  await expect(page.getByRole('heading', { name: 'Everything is working' })).toBeVisible();
  const backups = page.getByRole('table');
  await expect(backups.getByRole('row')).toHaveCount(4);
  await expect(backups).toContainText('Before the upgrade from 0041 to 0042');
  await expect(backups).toContainText('47 MB');
  await expect(backups.getByRole('row').nth(1)).toContainText('You took this one');  // the newest first
  await expect(backups.getByRole('row').nth(2)).toContainText('from 0041 to 0042');
  await expect(page.getByRole('img', { name: '12% of the volume used' })).toBeVisible();
  host.answer['/api/owner/console/system'] = route => route.fulfill({ json: { ...data.system(), serving: false, backups: [],
    outbox: { unexported: 40, oldest_age_s: 300 } } });
  await page.reload();
  await expect(page.getByRole('heading', { name: 'Something needs a look' })).toBeVisible();
  await expect(page.getByText('40 waiting, the oldest for 300 s')).toBeVisible();
  await expect(page.getByText('No backups yet.')).toBeVisible();
  expect(host.errors).toEqual([]);
});

test('the owner takes a backup, keeps the file and has one put back', async ({ page }) => {
  // Step 8's journey: the three writes the owner can make on their own data, each with this page's own Origin, and the
  // restart in between — the agent stops, the supervisor puts the backup back, and the page says so until it is back.
  const host = await appliance(page);
  const made = { name: '20261026T140000Z-backup.dump', bytes: 12_500_000, taken_at: '20261026T140000Z',
    kind: 'owner' as const, from_revision: null, to_revision: null };
  let state = data.system();
  host.answer['/api/owner/console/system'] = route => route.fulfill({ json: state });
  host.answer['/api/owner/console/backups'] = route => {
    state = { ...state, backups: [...state.backups, made] };
    return route.fulfill({ status: 201, json: made });
  };
  await page.goto('/console/system');
  const table = page.getByRole('table');
  await expect(table.getByRole('row')).toHaveCount(4);

  await page.getByRole('button', { name: 'Back up now' }).click();
  await expect(page.getByRole('status')).toContainText('Backup made (13 MB).');
  await expect(table.getByRole('row')).toHaveCount(5);
  await expect(table.getByRole('row').nth(1)).toContainText('You took this one');

  // The file itself: each row's link is a download (not a page) of that one backup, from the route that serves it.
  // A download leaves the page's own network, so the bytes are checked against a real container in the image check
  // (deploy/appliance/check.sh, case backup).
  const link = table.getByRole('row').nth(1).getByRole('link', { name: 'Download' });
  await expect(link).toHaveAttribute('href', `/api/owner/console/backups/${made.name}`);
  await expect(link).toHaveAttribute('download', made.name);

  // A restore is a confirmed change: what it replaces is said before it happens.
  await table.getByRole('row').nth(1).getByRole('button', { name: 'Put back' }).click();
  const dialog = page.getByRole('dialog');
  await expect(dialog).toContainText('Put this backup back?');
  await expect(dialog).toContainText('conversations, activity records and settings');
  // A backup that is gone by now (another backup pruned it): the dialog says so and stays open.
  host.answer['/api/owner/console/restore'] = route => route.fulfill({ status: 409, json: { detail: 'there is no backup by that name on this server' } });
  await dialog.getByRole('button', { name: 'Put back and restart' }).click();
  await expect(dialog).toContainText('no longer on this server');
  await expect(page.getByRole('status')).toHaveCount(0);

  host.answer['/api/owner/console/restore'] = route => {
    state = { ...state, restore_asked: { backup: made.name, asked_at: new Date(data.NOW).toISOString() } };
    return route.fulfill({ status: 202, json: { backup: made.name, restarting: true } });
  };
  await dialog.getByRole('button', { name: 'Put back and restart' }).click();
  await expect(page.getByRole('dialog')).toBeHidden();
  await expect(page.getByRole('status').first()).toContainText('Putting the backup from');
  // While the agent is down its reads fail; the page keeps asking and says nothing is wrong yet.
  host.answer['/api/owner/console/system'] = route => route.abort('connectionrefused');
  await page.clock.fastForward(4_000);
  await expect(page.getByRole('status').first()).toContainText('Putting the backup from');
  await expect(page.getByText('This could not be loaded')).toHaveCount(0);

  state = { ...state, restore_asked: null,
    last_restore: { backup: made.name, ok: true, at: new Date(data.NOW + 60_000).toISOString() } };
  host.answer['/api/owner/console/system'] = route => route.fulfill({ json: state });
  await page.clock.fastForward(4_000);
  await expect(page.getByRole('status').first()).toContainText('The backup is back');
  await expect(page.getByText('Last put back:')).toBeVisible();

  const writes = host.writes.filter(write => write.path.startsWith('/api/owner/console/'));
  expect(writes.map(write => `${write.method} ${write.path}`)).toEqual([
    'POST /api/owner/console/backups', 'POST /api/owner/console/restore', 'POST /api/owner/console/restore']);
  expect(writes.every(write => write.origin !== undefined)).toBe(true);
  expect(writes[2].body).toEqual({ backup: made.name });
  expect(host.errors).toEqual([]);
});

test('each way a backup can be refused is told as what it is', async ({ page }) => {
  // The three answers the host gives are three different things for the owner: look at the log, wait, or make room.
  const host = await appliance(page);
  const refusals: [number, string, string][] = [
    [500, "the backup could not be made; this server's log says why", 'The backup could not be made'],
    [409, 'a backup is already being made', 'already being made'],
    [507, 'there is not enough room left on the volume for a backup', 'not enough room left'],
  ];
  await page.goto('/console/system');
  for (const [status, detail, shown] of refusals) {
    host.answer['/api/owner/console/backups'] = route => route.fulfill({ status, json: { detail } });
    await page.getByRole('button', { name: 'Back up now' }).click();
    await expect(page.getByRole('alert')).toContainText(shown);
    await expect(page.getByRole('table').getByRole('row')).toHaveCount(4);  // and no row that is not there
  }
  expect(host.errors).toEqual([]);
});

test('while a backup is being written, nothing asks for a restart', async ({ page }) => {
  // A restore stops the agent, which would kill the `pg_dump` that is running and orphan its half-written file.
  const host = await appliance(page);
  let release = () => {};
  host.answer['/api/owner/console/backups'] = async route => {
    await new Promise<void>(resolve => { release = resolve; });
    return route.fulfill({ status: 500, json: { detail: 'enough' } });
  };
  await page.goto('/console/system');
  const row = page.getByRole('table').getByRole('row').nth(1);
  await expect(row.getByRole('button', { name: 'Put back' })).toBeEnabled();
  await page.getByRole('button', { name: 'Back up now' }).click();
  await expect(page.getByRole('button', { name: 'Backing up…' })).toBeDisabled();
  await expect(row.getByRole('button', { name: 'Put back' })).toBeDisabled();
  release();
  await expect(page.getByRole('button', { name: 'Back up now' })).toBeEnabled();
  await expect(row.getByRole('button', { name: 'Put back' })).toBeEnabled();
  expect(host.errors).toEqual([]);
});

for (const [theme, width] of [['dark', 1440], ['light', 1440], ['dark', 390], ['light', 390]] as const) {
  test(`every screen, ${theme}, ${width} px: no sideways scroll, no missing words, no page error`, async ({ page }) => {
    await page.setViewportSize({ width, height: 900 });
    await page.addInitScript(value => localStorage.setItem('agentogami_theme', value), theme);
    const host = await appliance(page);
    for (const route of routes) {
      await page.goto(`/console/${route}`);
      await expect(page.locator('#oc-main h1'), `/console/${route} has its heading`).toBeVisible();
      await expect(page.locator('.oc-skeleton')).toHaveCount(0);
      await expect(page.locator('html')).toHaveAttribute('data-theme', theme);
      expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth), `${route} scrolls sideways`).toBe(true);
      const text = await page.locator('body').innerText();
      expect(text, `${route} shows a message key`).not.toMatch(/owner\.[a-z]/);
      expect(text, `${route} shows an unfilled slot`).not.toMatch(/\{\w+\}/);
      await page.screenshot({ path: `${shots}/${route || 'overview'}-${theme}-${width}.png`, fullPage: true });
    }
    expect(host.errors).toEqual([]);
  });
}

test('Persian: the console reads right to left, every word its own, the charts mirrored', async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 900 });
  await page.addInitScript(() => localStorage.setItem('agentogami_studio_language', 'fa'));
  const host = await appliance(page);
  for (const route of ['', 'usage', 'tools', 'flags', 'system']) {
    await page.goto(`/console/${route}`);
    await expect(page.locator('html')).toHaveAttribute('dir', 'rtl');
    await expect(page.locator('#oc-main h1')).toBeVisible();
    await expect(page.locator('.oc-skeleton')).toHaveCount(0);
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth), `${route} scrolls sideways`).toBe(true);
    const text = await page.locator('body').innerText();
    expect(text).not.toMatch(/owner\.[a-z]/);
    expect(text, `${route} shows an unfilled slot`).not.toMatch(/\{\w+\}/);
    await page.screenshot({ path: `${shots}/${route || 'overview'}-fa-390.png`, fullPage: true });
  }
  await page.goto('/console');
  await expect(page.locator('.oc-lead')).toContainText('۶۴ گفتگو');
  expect(await page.locator('.oc-chart-svg').first().evaluate(svg => getComputedStyle(svg).scale)).toBe('-1 1');
  expect(host.errors).toEqual([]);
});

test(' the console shows the agent\'s tags in the client\'s names, with counts, and a tag chip lists that tag\'s conversations', async ({ page }) => {
  const host = await appliance(page);
  const listed = data.conversations();
  listed.items[0] = { ...listed.items[0], tags: ['delivery'] };
  listed.items[1] = { ...listed.items[1], tags: ['orders', 'gone_tag'] };
  host.answer['/api/conversations'] = (route, request) => {
    const tag = new URL(request.url()).searchParams.get('tag');
    return route.fulfill({ json: { ...listed, items: tag === 'orders' ? [listed.items[1]] : listed.items,
      tag_list: [{ id: 'orders', label: 'Orders', meaning: 'An order to make or change' }, { id: 'delivery', label: 'ارسال', meaning: '' }],
      tag_counts: { orders: 4, delivery: 1 } } });
  };
  await page.goto('/console/conversations');
  const tags = page.getByRole('group', { name: 'Tags' });
  await expect(tags.getByRole('button', { name: 'Orders 4' })).toBeVisible();
  await expect(tags.getByRole('button', { name: 'ارسال 1' })).toBeVisible();
  const order = page.getByRole('link', { name: /Please order 2 sangak/ });
  await expect(order).toContainText('Orders, gone_tag');   // an id no longer on the list shows as it is
  await tags.getByRole('button', { name: 'Orders 4' }).click();
  await expect.poll(() => host.reads.some(read => read.includes('tag=orders'))).toBe(true);
  await expect(page.getByRole('link', { name: /Can I order a birthday cake/ })).toHaveCount(0);
  expect(host.writes).toEqual([]);
  expect(host.errors).toEqual([]);
});
