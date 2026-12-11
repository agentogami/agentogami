import { defineConfig } from '@playwright/test';
// Studio defects found by the final end-to-end pass: usage units, version card, settings limits, plural counts. The host is mocked at the network edge.
const port = Number(process.env.FINALPASS_PORT ?? 5911);
export default defineConfig({
  testDir: './e2e', testMatch: ['final-pass.spec.ts'], workers: 1,
  reporter: [['list']], outputDir: `../build/final-pass-evidence/${port}`,
  use: { baseURL: `http://127.0.0.1:${port}`, trace: 'retain-on-failure', actionTimeout: 5000 },
  webServer: {
    command: `node node_modules/vite/bin/vite.js --host 127.0.0.1 --port ${port} --strictPort --config e2e/final-pass.vite.config.ts`,
    url: `http://127.0.0.1:${port}`, reuseExistingServer: false,
  },
});
