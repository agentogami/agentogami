import { defineConfig } from '@playwright/test';
export default defineConfig({
  testDir: './e2e', testMatch: 'invited-journey.spec.ts', workers: 1, timeout: 150_000,
  reporter: [['list']], outputDir: '../build/invited-journey-browser',
  use: { baseURL: 'http://127.0.0.1:5191', trace: 'retain-on-failure', actionTimeout: 10_000 },
  webServer: {
    command: 'node node_modules/vite/bin/vite.js build --config e2e/invited-journey.vite.config.ts && node node_modules/vite/bin/vite.js preview --host 127.0.0.1 --port 5191 --strictPort --config e2e/invited-journey.vite.config.ts',
    url: 'http://127.0.0.1:5191', reuseExistingServer: false, timeout: 150_000,
  },
});
