import { defineConfig } from '@playwright/test';
// BF.6 (brain-first-studio §4 BF.6): the brain home answers in place. A fixture host at the network edge; nothing else is needed.
export default defineConfig({
  testDir: './e2e', testMatch: 'brain-home.spec.ts', workers: 1,
  reporter: [['list']], outputDir: '../build/bf6-evidence/browser',
  use: { baseURL: 'http://127.0.0.1:5686', trace: 'retain-on-failure', actionTimeout: 5000 },
  webServer: {
    command: 'node node_modules/vite/bin/vite.js --host 127.0.0.1 --port 5686 --strictPort --config e2e/brain-home.vite.config.ts',
    url: 'http://127.0.0.1:5686', reuseExistingServer: false,
  },
});
