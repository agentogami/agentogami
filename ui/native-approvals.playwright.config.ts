import { defineConfig } from '@playwright/test';
export default defineConfig({
  testDir: './e2e', testMatch: 'native-approvals.spec.ts', workers: 1,
  reporter: [['list']], outputDir: '../build/item0514-evidence/browser',
  use: { baseURL: 'http://127.0.0.1:5187', trace: 'retain-on-failure', actionTimeout: 5000 },
  webServer: {
    command: 'node node_modules/vite/bin/vite.js --host 127.0.0.1 --port 5187 --strictPort --config e2e/native-approvals.vite.config.ts',
    url: 'http://127.0.0.1:5187', reuseExistingServer: false,
  },
});
