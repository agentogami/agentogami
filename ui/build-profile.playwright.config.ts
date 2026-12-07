import { defineConfig } from '@playwright/test';

// 05.18 isolated real browser, using an offline HTTP test transport.
export default defineConfig({
  testDir: './e2e', testMatch: ['build-profile.spec.ts', 'buildspec-report.spec.ts'], workers: 1,
  reporter: [['list']], outputDir: '../build/profile-evidence/browser',
  use: { baseURL: 'http://127.0.0.1:5188', trace: 'retain-on-failure' },
  webServer: {
    command: `"${process.execPath}" node_modules/vite/bin/vite.js --host 127.0.0.1 --port 5188 --strictPort --config e2e/build-profile.vite.config.ts`,
    url: 'http://127.0.0.1:5188', reuseExistingServer: false,
  },
});
