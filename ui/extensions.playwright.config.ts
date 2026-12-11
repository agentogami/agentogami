import { defineConfig } from '@playwright/test';

// The Studio extension seam (src/extensions): plain Studio (empty registry) must look as it always did, and a registered sample
// (e2e/fixtures/extensions) must show its tab, menu link and page. Two dev servers, one per registry; the backend is MOCKED in the
// browser (e2e/billing-fixtures.ts). Run: npm run test:e2e -- --config extensions.playwright.config.ts
const server = (port: number, env: Record<string, string>) => ({
  command: `node node_modules/vite/bin/vite.js --host 127.0.0.1 --port ${port} --strictPort --config e2e/extensions.vite.config.ts`,
  url: `http://127.0.0.1:${port}`, reuseExistingServer: false, timeout: 240_000, env,
});
export default defineConfig({
  testDir: './e2e', testMatch: ['extensions.spec.ts'], workers: 1, timeout: 60_000,
  reporter: [['list']], outputDir: '../build/extensions-evidence/browser',
  use: { trace: 'retain-on-failure', actionTimeout: 5000 },
  projects: [
    { name: 'plain', grep: /@plain/, use: { baseURL: 'http://127.0.0.1:5254' } },
    { name: 'registered', grep: /@registered/, use: { baseURL: 'http://127.0.0.1:5255' } },
  ],
  webServer: [server(5254, { STUDIO_EXTENSIONS: '' }), server(5255, { STUDIO_EXTENSIONS: 'sample' })],
});
