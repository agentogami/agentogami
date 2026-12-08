import { defineConfig } from '@playwright/test';
// The live work timeline (owner request 2026-10-21; product-ux.md 05.13): fixture host, real SSE bytes.
export default defineConfig({
  testDir: './e2e', testMatch: 'run-timeline.spec.ts', workers: 1,
  reporter: [['list']], outputDir: '../.tmp-run-timeline-browser',
  use: { baseURL: 'http://127.0.0.1:5233', trace: 'retain-on-failure' },
  webServer: {
    command: 'node node_modules/vite/bin/vite.js --host 127.0.0.1 --port 5233 --strictPort --config e2e/run-timeline.vite.config.ts',
    url: 'http://127.0.0.1:5233', reuseExistingServer: false,
  },
});
