import { mkdirSync } from 'node:fs';
import { join } from 'node:path';
import { expect, test } from '@playwright/test';

// the real host (tests_e2e/test_chat_handoff_browser.py) with an open chat page that never reloads, in the live order: the page
// opens, the visitor asks, the run streams and calls `hand_off_to_person`; the page must show the waiting sentence and the contact form
// within seconds; the visitor leaves a contact; the client's staff take the card; the page shows the answer. Screenshots go to
// HANDOFF_SHOTS when it is set.
const env = (name: string) => process.env[name]!;
const language = env('CHAT_E2E_LANGUAGE') as 'en' | 'fa';
const words = language === 'fa'
  ? { ask: 'می‌خواهم با یک نفر درباره کیک تولد صحبت کنم.', status: 'در انتظار تأیید تیم', label: 'ایمیل یا شماره تلفن', save: 'ذخیره راه تماس',
      saved: 'سپاس. تیم می‌تواند از همین راه با شما تماس بگیرد.', send: 'ارسال' }
  : { ask: 'I want to talk to a person about a birthday cake.', status: 'Waiting for the team to confirm this', label: 'Email or phone number',
      save: 'Save my contact', saved: 'Thank you. The team can reach you there.', send: 'Send' };

test(` an open page follows a hand-off on the real host with no reload (${language}, phone)`, async ({ page, request }) => {
  const shots = process.env.HANDOFF_SHOTS;
  const shot = async (name: string) => {
    if (!shots) return;
    mkdirSync(shots, { recursive: true });
    await page.screenshot({ path: join(shots, `d706-native-${language}-390-${name}.png`), fullPage: true });
  };
  let loads = 0;
  page.on('load', () => { loads += 1; });
  await page.setViewportSize({ width: 390, height: 844 });
  await page.goto('/chat.html');
  await page.getByRole('textbox').fill(words.ask);
  await page.getByRole('button', { name: words.send }).click();
  // the run streams, then waits on its hand-off card: the open page shows it without a reload
  await expect(page.locator('.chat-status')).toHaveText(words.status, { timeout: 15_000 });
  await expect(page.getByLabel(words.label)).toBeVisible({ timeout: 5_000 });
  await shot('waiting-form');
  await page.getByLabel(words.label).fill('sara@example.com');
  await page.getByRole('button', { name: words.save }).click();
  await expect(page.getByRole('status').filter({ hasText: words.saved })).toBeVisible();
  // the client's staff take it (the desk and the decision route, as the deployer calls them for the Studio's Inbox)
  const staff = { Authorization: `Bearer ${env('CHAT_E2E_STAFF')}` };
  const desk = await (await request.get(`${env('CHAT_E2E_API')}/api/staff-desk`, { headers: staff })).json();
  const [card] = desk.approvals.filter((item: { kind: string }) => item.kind === 'handoff');
  expect(card.reach).toEqual({ kind: 'email', value: 'sara@example.com', name: null });
  const decided = await request.post(`${env('CHAT_E2E_API')}/api/approvals/${card.approval_id}`, { headers: staff,
    data: { decision: 'approve', revision: card.revision, digest: card.digest } });
  expect(decided.status()).toBe(200);
  await expect(page.locator('.chat-turn--agent .chat-bubble').last()).toContainText('TAKEN-END', { timeout: 20_000 });
  await expect(page.locator('form.chat-contact')).toHaveCount(0);
  await shot('taken-answered');
  expect(loads, 'the page was never reloaded').toBe(1);
});
