import { defineConfig } from '@playwright/test';
export default defineConfig({
  testDir: './e2e', testMatch: 'native-console-host.spec.ts', workers: 1, timeout: 60000,
  reporter: [['list']], outputDir: '../build/item0513-native-evidence/browser',
  use: { baseURL: 'http://127.0.0.1:5191', trace: 'retain-on-failure', screenshot: 'only-on-failure' },
  webServer: {
    command: `"${process.execPath}" node_modules/vite/bin/vite.js --host 127.0.0.1 --port 5191 --strictPort --config e2e/native-console-host.vite.config.ts`,
    url: 'http://127.0.0.1:5191', reuseExistingServer: false,
  },
});
