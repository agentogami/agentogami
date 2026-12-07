import { defineConfig } from '@playwright/test';
export default defineConfig({
  testDir: './e2e', testMatch: 'reconnect.spec.ts', workers: 1,
  reporter: [['list']], outputDir: '../build/item0535/browser',
  use: { baseURL: 'http://127.0.0.1:5197', trace: 'retain-on-failure', actionTimeout: 5000 },
  webServer: {
    command: 'node node_modules/vite/bin/vite.js --host 127.0.0.1 --port 5197 --strictPort --config e2e/reconnect.vite.config.ts',
    url: 'http://127.0.0.1:5197', reuseExistingServer: false,
  },
});
