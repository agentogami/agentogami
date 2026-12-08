import { defineConfig } from '@playwright/test';
export default defineConfig({
  testDir: './e2e', testMatch: 'named-home.spec.ts', workers: 1,
  reporter: [['list']], outputDir: '../build/item0524-evidence/browser',
  use: { baseURL: 'http://127.0.0.1:5192', trace: 'retain-on-failure', actionTimeout: 5000 },
  webServer: {
    command: 'node node_modules/vite/bin/vite.js --host 127.0.0.1 --port 5192 --strictPort --config e2e/named-home.vite.config.ts',
    url: 'http://127.0.0.1:5192', reuseExistingServer: false,
  },
});
