import { defineConfig } from '@playwright/test';

export default defineConfig({
  testDir: './e2e', testMatch: 'inbox-native.spec.ts', workers: 1,
  reporter: [['list']], outputDir: '../.tmp-0528-browser-artifacts',
  use: { baseURL: 'http://127.0.0.1:5190', trace: 'retain-on-failure' },
  webServer: {
    command: 'node node_modules/vite/bin/vite.js --host 127.0.0.1 --port 5190 --strictPort --config e2e/inbox.vite.config.ts',
    url: 'http://127.0.0.1:5190', reuseExistingServer: false,
  },
});
