import { defineConfig } from '@playwright/test';
export default defineConfig({
  testDir: './e2e', testMatch: ['quality-tab.spec.ts', 'improvement-mounts.spec.ts'], workers: 1,
  reporter: [['list']], outputDir: '../build/item0554-evidence/browser',
  use: { baseURL: 'http://127.0.0.1:5354', trace: 'retain-on-failure', actionTimeout: 5000 },
  webServer: {
    command: 'node node_modules/vite/bin/vite.js --host 127.0.0.1 --port 5354 --strictPort --config e2e/quality-tab.vite.config.ts',
    url: 'http://127.0.0.1:5354', reuseExistingServer: false,
  },
});
