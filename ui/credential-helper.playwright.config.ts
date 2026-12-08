import { defineConfig } from '@playwright/test';
// 05.56: the helper's page (`/c/{token}`) against the real host. The host and its links come from
// tests_e2e/test_credential_helper_browser.py (HELPER_BASE, HELPER_LINKS); nothing is started here.
export default defineConfig({
  testDir: './e2e', testMatch: 'credential-helper.spec.ts', workers: 1, timeout: 60_000,
  reporter: [['list']], outputDir: '../build/item0556-evidence/helper',
  use: { baseURL: process.env.HELPER_BASE ?? 'http://127.0.0.1:1', trace: 'retain-on-failure', actionTimeout: 8000 },
});
