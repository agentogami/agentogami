import { defineConfig } from '@playwright/test';
// Models & Providers, the per-agent model card and the provider-aware usage section. The host is mocked in the browser
// (page.route in e2e/models-providers.spec.ts) with the shapes of hosts/provider_api.py. SHOT_DIR keeps the screenshots.
const port = Number(process.env.MODELS_E2E_PORT ?? 5731);
export default defineConfig({
  testDir: './e2e', testMatch: 'models-providers.spec.ts', workers: Number(process.env.MODELS_E2E_WORKERS ?? 2), timeout: 60_000,
  reporter: [['list']], outputDir: `../build/models-providers-evidence/${port}`,
  use: { baseURL: `http://127.0.0.1:${port}`, trace: 'retain-on-failure', actionTimeout: 5000 },
  webServer: {
    command: `node node_modules/vite/bin/vite.js --host 127.0.0.1 --port ${port} --strictPort --config e2e/models-providers.vite.config.ts`,
    url: `http://127.0.0.1:${port}`, reuseExistingServer: false, timeout: 240_000,
  },
});
