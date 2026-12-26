import { expect, test, type Page } from '@playwright/test';
import { journeyHost, moveTo, WS, type JourneyState } from './journey-fixtures';

/** A self-test asks its questions side by side and grades the answers afterwards, so most of its count moves while the answers are being
 * checked. The header's line and the conversation's card say what the number counts in each phase, and a live agent's header says the
 * test that runs on it. */
const design = `/workspaces/${WS}/agent/design`;
const strip = (page: Page) => page.getByRole('region', { name: /^(Where things stand|وضعیت کار)$/ }).locator('.status-strip-line');
const card = (page: Page) => page.locator('.selftest-progress');

const PHASES = {
  en: [
    [0, false, /asking the questions/, 'Testing your agent: asking the questions.'],
    // none checked yet: no count of nought, the bare sentence
    [0, true, /checking the answers(?!:)/, 'Testing your agent: every question was asked. The answers are being checked now.'],
    [4, true, /checking the answers: 4 of 10 checked/, 'Testing your agent: every question was asked. Checking the answers: 4 of 10 checked.'],
    // all checked, the result not written yet: a step on, never back to the bare sentence
    [10, true, /every answer is checked, putting the result together/, 'Testing your agent: every answer is checked. The result is being put together.'],
  ],
  fa: [
    [0, false, /در حال پرسیدن پرسش‌ها/, 'در حال آزمایش دستیار شما: پرسش‌ها پرسیده می‌شوند.'],
    [0, true, /در حال بررسی پاسخ‌ها(?!:)/, 'در حال آزمایش دستیار شما: همهٔ پرسش‌ها پرسیده شدند. اکنون پاسخ‌ها بررسی می‌شوند.'],
    [4, true, /بررسی پاسخ‌ها: [4۴] از (10|۱۰) بررسی شد/, /همهٔ پرسش‌ها پرسیده شدند\. بررسی پاسخ‌ها: [4۴] از (10|۱۰) بررسی شد\./],
    [10, true, /همهٔ پاسخ‌ها بررسی شد، نتیجه در حال آماده شدن است/, 'در حال آزمایش دستیار شما: همهٔ پاسخ‌ها بررسی شدند. اکنون نتیجه آماده می‌شود.'],
  ],
} as const;

const count = (state: JourneyState, done: number, checking: boolean) => {
  state.review = { ...state.review, self_test: { done, total: 10, checking, evaluation_id: 'ev-2' } };
};

for (const language of ['en', 'fa'] as const) {
  test(`${language}: the count says what it counts in each phase, in the header and the conversation card`, async ({ page }) => {
    await page.addInitScript(chosen => localStorage.setItem('agentogami_studio_language', chosen), language);
    const state = await journeyHost(page, 'testing');
    count(state, 0, false);
    await page.goto(design);
    for (const [done, checking, header, sentence] of PHASES[language]) {
      count(state, done, checking);
      await expect(strip(page)).toContainText(header, { timeout: 10_000 });
      await expect(card(page)).toContainText(sentence, { timeout: 10_000 });
      await expect(card(page).locator('progress')).toHaveAttribute('value', String(done));
    }
  });

  test(`${language}: a live agent's header says the self-test that runs on it, and drops it when the test ends`, async ({ page }) => {
    await page.addInitScript(chosen => localStorage.setItem('agentogami_studio_language', chosen), language);
    const state = await journeyHost(page, 'live');
    const before = state.review;
    state.review = { ...before, test: { state: 'running', passed: null, of: null } };
    count(state, 4, true);
    await page.goto(design);
    const live = language === 'en' ? /[Vv]ersion 1 is live/ : /نسخهٔ (1|۱)/;
    await expect(strip(page)).toContainText(live, { timeout: 15_000 });
    await expect(strip(page)).toContainText(PHASES[language][2][2]);
    moveTo(state, 'live');
    await expect(strip(page)).not.toContainText(PHASES[language][2][2], { timeout: 10_000 });
    await expect(strip(page)).toContainText(live);
  });
}
