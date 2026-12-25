import { defineConfig } from '@playwright/test';
export default defineConfig({
  testDir: './e2e', testMatch: ['attachments.spec.ts', 'selftest-notice.spec.ts', 'selftest-result-words.spec.ts', 'report-shown-live.spec.ts'], workers: 1, timeout: 30000,
  reporter: [['list']], outputDir: '../build/item0536-evidence/browser',
  use: { baseURL: 'http://127.0.0.1:5193', trace: 'retain-on-failure', screenshot: 'only-on-failure' },
  webServer: {
    command: `"${process.execPath}" node_modules/vite/bin/vite.js --host 127.0.0.1 --port 5193 --strictPort --config e2e/attachments.vite.config.ts`,
    url: 'http://127.0.0.1:5193', reuseExistingServer: false,
  },
});
