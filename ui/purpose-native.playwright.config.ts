import { defineConfig } from '@playwright/test';
export default defineConfig({
  testDir: './e2e', testMatch: 'purpose-native.spec.ts', workers: 1, timeout: 30000,
  reporter: [['list']], outputDir: '../.tmp-0537-browser',
  use: { baseURL: 'http://127.0.0.1:5297', trace: 'retain-on-failure', actionTimeout: 5000 },
  webServer: {
    command: 'node node_modules/vite/bin/vite.js --host 127.0.0.1 --port 5297 --strictPort --config e2e/purpose.vite.config.ts',
    url: 'http://127.0.0.1:5297', reuseExistingServer: false,
  },
});
