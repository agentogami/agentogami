import { defineConfig } from '@playwright/test';
// Fixes for the e2e lane-B UI findings (M1-M7 and the low items). UI-only fixtures: the host is answered at the network edge.
// Its own port (E2E_B_PORT) so builders can run beside each other and beside the other specs. E2E_B_MATCH narrows the specs.
const port = Number(process.env.E2E_B_PORT ?? 5611);
export default defineConfig({
  testDir: './e2e', testMatch: process.env.E2E_B_MATCH ?? 'e2e-b-*.spec.ts', workers: 1,
  reporter: [['list']], outputDir: `../build/e2e-b-ui-evidence/${port}`,
  use: { baseURL: `http://127.0.0.1:${port}`, trace: 'retain-on-failure', actionTimeout: 5000 },
  webServer: {
    command: `node node_modules/vite/bin/vite.js --host 127.0.0.1 --port ${port} --strictPort --config e2e/e2e-b.vite.config.ts`,
    url: `http://127.0.0.1:${port}`, reuseExistingServer: false,
  },
});
