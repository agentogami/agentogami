import { defineConfig } from '@playwright/test';
// T05.22 walk test: its own port, so it can run beside the other native specs.
export default defineConfig({
  testDir: './e2e', testMatch: 'walk-native.spec.ts', workers: 1, timeout: 60_000,
  reporter: [['list']], outputDir: '../build/item0522-evidence/walk',
  use: { baseURL: 'http://127.0.0.1:5224', trace: 'retain-on-failure', actionTimeout: 5000 },
  webServer: {
    command: 'node node_modules/vite/bin/vite.js --host 127.0.0.1 --port 5224 --strictPort --config e2e/walk-native.vite.config.ts',
    url: 'http://127.0.0.1:5224', reuseExistingServer: false,
  },
});
