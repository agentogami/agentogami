import { defineConfig } from '@playwright/test';

// UI transport checks only; the real host/DB guarantees live in Python tests.
export default defineConfig({
  testDir: './e2e', testMatch: 'session-mode.spec.ts', workers: 1,
  reporter: [['list']], outputDir: '../.tmp-0530-browser',
  use: { baseURL: 'http://127.0.0.1:5185', trace: 'retain-on-failure' },
  webServer: {
    command: 'node node_modules/vite/bin/vite.js --host 127.0.0.1 --port 5185 --strictPort --config e2e/session-mode.vite.config.ts',
    url: 'http://127.0.0.1:5185', reuseExistingServer: false,
  },
});
