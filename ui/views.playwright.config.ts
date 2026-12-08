import { defineConfig } from '@playwright/test';
// 05.27: its own port, so it can run beside the other fixture specs.
export default defineConfig({
  testDir: './e2e', testMatch: 'views.spec.ts', workers: 1,
  reporter: [['list']], outputDir: '../build/item0527-evidence/views',
  use: { baseURL: 'http://127.0.0.1:5527', trace: 'retain-on-failure', actionTimeout: 5000 },
  webServer: {
    command: 'node node_modules/vite/bin/vite.js --host 127.0.0.1 --port 5527 --strictPort --config e2e/views.vite.config.ts',
    url: 'http://127.0.0.1:5527', reuseExistingServer: false,
  },
});
