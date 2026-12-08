import { defineConfig } from '@playwright/test';
export default defineConfig({
  testDir: './e2e', testMatch: 'blueprint-tiles.spec.ts', workers: 1,
  reporter: [['list']], outputDir: '../build/item0526-evidence/tiles-browser',
  use: { baseURL: 'http://127.0.0.1:5355', trace: 'retain-on-failure', actionTimeout: 5000 },
  webServer: {
    command: 'node node_modules/vite/bin/vite.js --host 127.0.0.1 --port 5355 --strictPort --config e2e/blueprint-tiles.vite.config.ts',
    url: 'http://127.0.0.1:5355', reuseExistingServer: false,
  },
});
