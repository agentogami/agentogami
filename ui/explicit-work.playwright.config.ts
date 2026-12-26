import { defineConfig } from '@playwright/test';
export default defineConfig({
  testDir: './e2e', testMatch: 'explicit-work.spec.ts', workers: 1,
  // The last case needs a real host: tests_e2e/test_explicit_work_browser.py starts one and runs it by name.
  grepInvert: process.env.STUDIO_NATIVE_BASE ? undefined : /native explicit Work/,
  reporter: [['list']], outputDir: '../build/item0531/browser',
  use: { baseURL: 'http://127.0.0.1:5194', trace: 'retain-on-failure', actionTimeout: 5000 },
  webServer: {
    command: 'node node_modules/vite/bin/vite.js --host 127.0.0.1 --port 5194 --strictPort --config e2e/explicit-work.vite.config.ts',
    url: 'http://127.0.0.1:5194', reuseExistingServer: false,
  },
});
