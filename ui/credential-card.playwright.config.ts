import { defineConfig } from '@playwright/test';
export default defineConfig({
  testDir: './e2e', testMatch: 'credential-card.spec.ts', workers: 1, timeout: 30000,
  reporter: [['list']], outputDir: '../build/item0488-evidence/browser',
  use: { baseURL: 'http://127.0.0.1:5223', trace: 'off', screenshot: 'only-on-failure' },
  webServer: {
    command: `"${process.execPath}" node_modules/vite/bin/vite.js --host 127.0.0.1 --port 5223 --strictPort --config e2e/credential-card.vite.config.ts`,
    url: 'http://127.0.0.1:5223', reuseExistingServer: false,
  },
});
