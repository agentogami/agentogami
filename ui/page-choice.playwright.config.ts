import { defineConfig } from '@playwright/test';
export default defineConfig({
  testDir: './e2e', testMatch: 'page-choice.spec.ts', workers: 1, timeout: 30000,
  reporter: [['list']], outputDir: '../build/page-choice-browser',
  use: { baseURL: 'http://127.0.0.1:5881', trace: 'retain-on-failure', actionTimeout: 5000 },
  webServer: {
    command: `"${process.execPath}" node_modules/vite/bin/vite.js --host 127.0.0.1 --port 5881 --strictPort --config e2e/page-choice.vite.config.ts`,
    url: 'http://127.0.0.1:5881', reuseExistingServer: false,
  },
});
