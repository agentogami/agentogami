import { defineConfig } from '@playwright/test';
import os from 'node:os';
import path from 'node:path';

const HOME = process.env.E2E_A_HOME_DIR ?? path.join(os.homedir(), 'agentogami-temp/claude-gates/stage5/e2e-a-rerun');
const phone = { viewport: { width: 390, height: 844 }, isMobile: true, hasTouch: true, deviceScaleFactor: 2 };
const desktop = { viewport: { width: 1440, height: 900 } };
// The journey runs in all four; edge cases run on the two English projects unless the case is about Persian or the phone.
export default defineConfig({
  testDir: '.', testMatch: /.*\.spec\.ts$/, workers: 1, fullyParallel: false, retries: 0,
  timeout: 300_000, expect: { timeout: 20_000 },
  reporter: [['list'], ['json', { outputFile: path.join(HOME, 'results', `results-${process.env.E2E_A_RESULTS ?? new Date().toISOString().replace(/[:.]/g, '-')}.json`) }]],
  outputDir: path.join(HOME, 'artifacts'),
  use: { baseURL: process.env.E2E_A_UI ?? 'http://127.0.0.1:18290', trace: 'retain-on-failure', actionTimeout: 15_000 },
  projects: [
    { name: 'desktop-en', use: { ...desktop, lang: 'en', locale: 'en-US' } },
    { name: 'phone-en', use: { ...phone, lang: 'en', locale: 'en-US' } },
    { name: 'desktop-fa', use: { ...desktop, lang: 'fa', locale: 'fa-IR' } },
    { name: 'phone-fa', use: { ...phone, lang: 'fa', locale: 'fa-IR' } },
  ],
});
