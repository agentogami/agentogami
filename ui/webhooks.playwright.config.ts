import { defineConfig } from '@playwright/test';
// the Webhooks panel on the Agent page's live tab. UI-only fixtures: the webhooks routes are mocked at the network edge.
const port = Number(process.env.WEBHOOKS_PORT ?? 5898);
export default defineConfig({
  testDir: './e2e', testMatch: ['webhooks.spec.ts'], workers: 1,
  reporter: [['list']], outputDir: `../build/webhooks-evidence/${port}`,
  use: { baseURL: `http://127.0.0.1:${port}`, trace: 'retain-on-failure', actionTimeout: 5000 },
  webServer: {
    command: `node node_modules/vite/bin/vite.js --host 127.0.0.1 --port ${port} --strictPort --config e2e/connect.vite.config.ts`,
    url: `http://127.0.0.1:${port}`, reuseExistingServer: false,
  },
});
