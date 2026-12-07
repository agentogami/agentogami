import { defineConfig } from '@playwright/test';

export default defineConfig({
  testDir: './e2e', testMatch: 'scaffold-execution.spec.ts', workers: 1,
  reporter: [['list']], outputDir: '../.tmp-0520-browser',
  use: { baseURL: 'http://127.0.0.1:5186', trace: 'retain-on-failure' },
  webServer: {
    command: 'node node_modules/vite/bin/vite.js --host 127.0.0.1 --port 5186 --strictPort --config e2e/design-system.vite.config.ts',
    url: 'http://127.0.0.1:5186', reuseExistingServer: false,
  },
});
