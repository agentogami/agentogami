import { defineConfig } from '@playwright/test';
//  phase 1: the Connect panel and the /connect route. UI-only fixtures: the connect, developer-keys and /v1 reads are mocked at the network edge.
const port = Number(process.env.CONNECT_PORT ?? 5897);
export default defineConfig({
  testDir: './e2e', testMatch: ['connect.spec.ts'], workers: 1,
  reporter: [['list']], outputDir: `../build/connect-evidence/${port}`,
  use: { baseURL: `http://127.0.0.1:${port}`, trace: 'retain-on-failure', actionTimeout: 5000 },
  webServer: {
    command: `node node_modules/vite/bin/vite.js --host 127.0.0.1 --port ${port} --strictPort --config e2e/connect.vite.config.ts`,
    url: `http://127.0.0.1:${port}`, reuseExistingServer: false,
  },
});
