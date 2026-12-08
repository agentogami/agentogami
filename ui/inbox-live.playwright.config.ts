import { defineConfig } from '@playwright/test';
// RF-53: the live agents' cards in the Inbox, with the host answered at the network edge. Own port, own vite cache.
export default defineConfig({
  testDir: './e2e', testMatch: ['inbox-live.spec.ts'], workers: 1,
  reporter: [['list']], outputDir: '../build/rf53-evidence/browser',
  use: { baseURL: 'http://127.0.0.1:5393', trace: 'retain-on-failure', actionTimeout: 5000 },
  webServer: {
    command: 'node node_modules/vite/bin/vite.js --host 127.0.0.1 --port 5393 --strictPort --config e2e/inbox-live.vite.config.ts',
    url: 'http://127.0.0.1:5393', reuseExistingServer: false,
  },
});
