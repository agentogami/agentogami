import { defineConfig } from '@playwright/test';
// started by tests_e2e/test_owner_conversations_browser.py (a real host, a customer who is not staff), never by the fixture runner.
export default defineConfig({
  testDir: './e2e', testMatch: 'owner-conversations.spec.ts', workers: 1, timeout: 150_000,
  reporter: [['list']], outputDir: '../build/owner-conversations-browser',
  use: { baseURL: 'http://127.0.0.1:5195', trace: 'retain-on-failure', actionTimeout: 10_000 },
  webServer: {
    command: 'node node_modules/vite/bin/vite.js build --config e2e/owner-conversations.vite.config.ts && node node_modules/vite/bin/vite.js preview --host 127.0.0.1 --port 5195 --strictPort --config e2e/owner-conversations.vite.config.ts',
    url: 'http://127.0.0.1:5195', reuseExistingServer: false, timeout: 150_000,
  },
});
