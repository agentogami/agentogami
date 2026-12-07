import { defineConfig } from '@playwright/test';

// 05.18 isolated UI transport; no backend or model process.
export default defineConfig({
  testDir: './e2e', testMatch: 'buildspec-report.spec.ts', workers: 1,
  reporter: [['list']], outputDir: '../build/item0518-evidence/browser',
  use: { baseURL: 'http://127.0.0.1:5184', trace: 'retain-on-failure' },
  webServer: {
    command: 'node node_modules/vite/bin/vite.js --host 127.0.0.1 --port 5184 --strictPort --config e2e/buildspec.vite.config.ts',
    url: 'http://127.0.0.1:5184', reuseExistingServer: false,
  },
});
