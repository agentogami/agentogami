import { defineConfig } from '@playwright/test';
// Design kit v2 evidence: the screenshot tour (e2e/design-shots.spec.ts). Not in the fixture run; its own port.
const port = Number(process.env.SHOTS_PORT ?? 5691);
export default defineConfig({
  testDir: './e2e', testMatch: 'design-shots.spec.ts', workers: 1, timeout: 120_000,
  reporter: [['list']], outputDir: '../build/design-shots-results',
  use: { baseURL: `http://127.0.0.1:${port}`, actionTimeout: 8000 },
  webServer: {
    command: `node node_modules/vite/bin/vite.js --host 127.0.0.1 --port ${port} --strictPort --config e2e/e2e-b.vite.config.ts`,
    url: `http://127.0.0.1:${port}`, reuseExistingServer: false,
  },
});
