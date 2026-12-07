import { defineConfig } from '@playwright/test';
export default defineConfig({
  testDir: './e2e', testMatch: 'copy-offer-journey.spec.ts', workers: 1, timeout: 480_000,
  reporter: [['list']], outputDir: '../build/copy-offer-journey-browser',
  use: { baseURL: 'http://127.0.0.1:5193', trace: 'retain-on-failure', actionTimeout: 10_000 },
  webServer: {
    command: 'node node_modules/vite/bin/vite.js build --config e2e/copy-offer-journey.vite.config.ts && node node_modules/vite/bin/vite.js preview --host 127.0.0.1 --port 5193 --strictPort --config e2e/copy-offer-journey.vite.config.ts',
    url: 'http://127.0.0.1:5193', reuseExistingServer: false, timeout: 150_000,
  },
});
