import { defineConfig } from '@playwright/test';
export default defineConfig({
  testDir: './e2e', testMatch: 'designer-native.spec.ts', workers: 1, timeout: 30000,
  reporter: [['list']], outputDir: '../build/designer-native-browser',
  use: { baseURL: 'http://127.0.0.1:5875', trace: 'retain-on-failure', actionTimeout: 5000 },
  webServer: {
    command: `"${process.execPath}" node_modules/vite/bin/vite.js --host 127.0.0.1 --port 5875 --strictPort --config e2e/designer-native.vite.config.ts`,
    url: 'http://127.0.0.1:5875', reuseExistingServer: false,
  },
});
