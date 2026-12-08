import { defineConfig } from '@playwright/test';
// Docker feature step 6: the appliance owner's console journeys, with the host answered at the network edge. Own port,
// own vite cache, a polling file watcher (e2e/console.vite.config.ts).
export default defineConfig({
  testDir: './e2e', testMatch: ['console.spec.ts'], workers: 1, timeout: 60_000,
  reporter: [['list']], outputDir: '../build/appliance-console-evidence/browser',
  use: { baseURL: 'http://127.0.0.1:5362', trace: 'retain-on-failure', actionTimeout: 10_000 },
  webServer: {
    command: 'node node_modules/vite/bin/vite.js --host 127.0.0.1 --port 5362 --strictPort --config e2e/console.vite.config.ts',
    url: 'http://127.0.0.1:5362/console', reuseExistingServer: false,
  },
});
