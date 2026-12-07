import { defineConfig } from '@playwright/test';
// T05.57b: UI-only fixture, no backend. Its own port (env-overridable) so it can run beside the other specs.
const port = Number(process.env.RTL_CARDS_PORT ?? 5557);
export default defineConfig({
  testDir: './e2e', testMatch: 'rtl-cards.spec.ts', workers: 1,
  reporter: [['list']], outputDir: '../build/item0557-evidence/cards',
  use: { baseURL: `http://127.0.0.1:${port}`, trace: 'retain-on-failure', actionTimeout: 5000 },
  webServer: {
    command: `node node_modules/vite/bin/vite.js --host 127.0.0.1 --port ${port} --strictPort --config e2e/rtl-cards.vite.config.ts`,
    url: `http://127.0.0.1:${port}/e2e/rtl-cards.html`, reuseExistingServer: false,
  },
});
