import { defineConfig } from '@playwright/test';

export default defineConfig({
  testDir: './e2e', testMatch: 'questions.spec.ts', workers: 1,
  reporter: [['list']], outputDir: '../.tmp-0515-browser',
  use: { baseURL: 'http://127.0.0.1:5183', trace: 'retain-on-failure' },
  webServer: {
    command: 'node node_modules/vite/bin/vite.js --host 127.0.0.1 --port 5183 --strictPort --config e2e/questions.vite.config.ts',
    url: 'http://127.0.0.1:5183', reuseExistingServer: false,
  },
});
