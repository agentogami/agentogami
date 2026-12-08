import { defineConfig } from '@playwright/test';

// UI-only foundation: no backend/model process. Test transport supplies reads.
export default defineConfig({
  testDir: './e2e', testMatch: 'design-system.spec.ts', workers: 1,
  reporter: [['list']], outputDir: '../.tmp-0523-browser',
  use: { baseURL: 'http://127.0.0.1:5178', trace: 'retain-on-failure' },
  webServer: {
    command: 'node node_modules/vite/bin/vite.js --host 127.0.0.1 --port 5178 --strictPort --config e2e/design-system.vite.config.ts',
    url: 'http://127.0.0.1:5178', reuseExistingServer: false,
  },
});
