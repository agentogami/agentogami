import { defineConfig } from '@playwright/test';
export default defineConfig({
  testDir: './e2e', testMatch: 'native-console.spec.ts', workers: 1,
  reporter: [['list']], outputDir: '../.tmp-0513-browser',
  use: { baseURL: 'http://127.0.0.1:5186', trace: 'retain-on-failure' },
  webServer: {
    command: 'node node_modules/vite/bin/vite.js --host 127.0.0.1 --port 5186 --strictPort --config e2e/native-console.vite.config.ts',
    url: 'http://127.0.0.1:5186', reuseExistingServer: false,
  },
});
