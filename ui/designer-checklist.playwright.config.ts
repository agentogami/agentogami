import { defineConfig } from '@playwright/test';
// the designer's checklist in the design conversation; its own port, so it can run beside the other fixture specs.
export default defineConfig({
  testDir: './e2e', testMatch: 'designer-checklist.spec.ts', workers: 1,
  reporter: [['list']], outputDir: '../build/d796-checklist/browser',
  use: { baseURL: 'http://127.0.0.1:5796', trace: 'retain-on-failure', actionTimeout: 5000 },
  webServer: {
    command: 'node node_modules/vite/bin/vite.js --host 127.0.0.1 --port 5796 --strictPort --config e2e/designer-checklist.vite.config.ts',
    url: 'http://127.0.0.1:5796', reuseExistingServer: false,
  },
});
