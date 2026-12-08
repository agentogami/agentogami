import { defineConfig } from '@playwright/test';
// T05.56 (the card's guided steps and "send to my developer"): UI-only fixture, mocked at the network edge. Own port.
const port = Number(process.env.CREDENTIAL_HELP_PORT ?? 5563);
export default defineConfig({
  testDir: './e2e', testMatch: 'credential-help.spec.ts', workers: 1, timeout: 30000,
  reporter: [['list']], outputDir: '../build/item0556-evidence/browser',
  use: { baseURL: `http://127.0.0.1:${port}`, trace: 'off', screenshot: 'only-on-failure' },
  webServer: {
    command: `node node_modules/vite/bin/vite.js --host 127.0.0.1 --port ${port} --strictPort --config e2e/credential-help.vite.config.ts`,
    url: `http://127.0.0.1:${port}/e2e/credential-help.html`, reuseExistingServer: false,
  },
});
