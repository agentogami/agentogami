/** Lane A, re-test round (2026-10-18): probes for defects found while re-running the journey on the integrated tree. Each is a soft check
 * with a screenshot (`r<N>-...__<project>.png`), so one defect never hides another.
 *   R1  the Agent page is named by what the person asked for (D14/), not by a placeholder, also right after the first message
 *   R2  Home, the Inbox, the approvals list and a blueprint answer in a second or two with 20 build cards waiting (the host's cost per waiting card)
 *   R3  the Persian page has no English placeholder name (05.57) */
import { test, expect, msg, pane, visibleText, shotTall, Journey, sendChat, pendingCard, type Page } from './lib';

test('R1 the Agent page is named by the purpose once the designer has answered (no placeholder name)', async ({ page, api, signedIn, shot, text, lang }, info) => {
  test.setTimeout(240_000);
  await signedIn(page);
  const t = (key: string) => msg(lang, key);
  await page.goto('/');
  await page.getByLabel(t('home.describe')).fill(text.cafe);
  await page.getByRole('button', { name: t('home.send'), exact: true }).click();
  await page.waitForURL(/\/workspaces\/ws_[0-9a-f]{12}\/agent\/design\?brain_run=/, { timeout: 30_000 });
  await expect(page.getByRole('button', { name: t('run.stop'), exact: true })).toHaveCount(0, { timeout: 90_000 });
  await page.waitForTimeout(2000);
  const first = text.cafe.split(/[.!?؟]/)[0].slice(0, 20);
  const heading = page.getByRole('heading', { level: 1 }).first();
  const live = await expect(heading).toContainText(first, { timeout: 20_000 }).then(() => true, () => false);
  await shot('r1-agent-page-heading-after-first-message');
  expect.soft(live, `the Agent page heading names the agent by its purpose ("${first}...") without a reload; it says: "${await heading.innerText()}"`).toBe(true);
  expect.soft(await page.locator('nav[aria-label*="readcrumb"], .breadcrumb').first().innerText().catch(() => ''), 'the breadcrumb is not a placeholder either')
    .not.toMatch(/New agent|Your agent/);
  await page.reload();
  await page.waitForTimeout(8000);                                              // the list of agents (Home's read) may take a while: see R2
  await shot('r1-agent-page-heading-after-reload');
  expect.soft(await heading.innerText(), 'after a reload the heading is the purpose, not a placeholder, within 8 s').toContain(first);
});

test('R2 with 20 build cards waiting, Home, the Inbox, the approvals list and a blueprint still answer in a second or two', async ({ api, lang, signedIn, page, shot }, info) => {
  test.skip(info.project.name !== 'desktop-en', 'one project is enough: this is the host, not the screen');
  test.setTimeout(900_000);
  const timed = async (path: string) => { const started = Date.now(); await api.json(path); return Date.now() - started; };
  const first = await pendingCard(api);
  const rows: Record<string, Record<string, number>> = { '1 waiting': {} };
  const measure = async (label: string) => {
    rows[label] = { home: await timed('/api/home'), inbox: await timed('/api/inbox'), approvals: await timed('/api/approvals'), blueprint: await timed(`/api/workspaces/${first.ws}/blueprint`) };
  };
  await measure('1 waiting');
  for (let n = 0; n < 9; n++) await pendingCard(api);
  await measure('10 waiting');
  for (let n = 0; n < 10; n++) await pendingCard(api);
  await measure('20 waiting');
  const agents = (await api.json('/api/home')).agents.length;
  test.info().annotations.push({ type: `latency ms (${agents} agents)`, description: JSON.stringify(rows) });
  const twenty = rows['20 waiting'];
  expect.soft(twenty.inbox, `the Inbox answers in under 1.5 s with 20 waiting build cards (${agents} agents): ${JSON.stringify(twenty)}`).toBeLessThan(1500);
  expect.soft(twenty.approvals, 'the approvals list answers in under 1.5 s with 20 waiting cards').toBeLessThan(1500);
  expect.soft(twenty.blueprint, 'a blueprint answers in under 1.5 s with 20 waiting cards').toBeLessThan(1500);
  expect.soft(twenty.home, `Home answers in under 3 s with ${agents} agents`).toBeLessThan(3000);
  try { for (const a of (await api.approvals()).filter(x => x.status === 'pending')) await api.decide(a, 'deny'); } catch { /* best effort */ }
});

test('R3 a Persian page shows no English placeholder name', async ({ page, api, signedIn, shot, text, lang }, info) => {
  test.skip(lang !== 'fa', 'Persian only');
  await signedIn(page);
  const { ws } = await pendingCard(api, text.cafe, text.build);
  await page.goto(`/workspaces/${ws}/agent/design`);
  await expect(page.getByRole('region', { name: /^(Approval request|درخواست تأیید)$/ })).toBeVisible({ timeout: 30_000 });
  await page.waitForTimeout(8000);
  await shot('r3-persian-agent-page');
  const body = await visibleText(page);
  expect.soft(body, 'no "New agent" / "Your agent" placeholder on a Persian page').not.toMatch(/New agent|Your agent/);
});
