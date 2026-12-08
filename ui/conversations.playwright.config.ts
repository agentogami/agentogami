import { defineConfig } from '@playwright/test';
// 05.58 / T05.58d: the Conversations tab, with the host answered at the network edge. Own port, own vite cache.
export default defineConfig({
  testDir: './e2e', testMatch: ['conversations.spec.ts'], workers: 1,
  reporter: [['list']], outputDir: '../build/item0558-evidence/browser',
  use: { baseURL: 'http://127.0.0.1:5358', trace: 'retain-on-failure', actionTimeout: 5000 },
  webServer: {
    command: 'node node_modules/vite/bin/vite.js --host 127.0.0.1 --port 5358 --strictPort --config e2e/conversations.vite.config.ts',
    url: 'http://127.0.0.1:5358', reuseExistingServer: false,
  },
});
