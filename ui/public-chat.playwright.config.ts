import { defineConfig } from '@playwright/test';
// the delivered chat page and widget as the platform serves them under /agents/<slug>/ (hosts/agent_gateway.py). The spec
// builds the real page into a temporary folder and plays the gateway with page.route, so it needs no server and no port.
export default defineConfig({
  testDir: './e2e', testMatch: 'public-chat.spec.ts', workers: 1, timeout: 120_000,
  reporter: [['list']], outputDir: '../build/d509-evidence/public-chat',
  use: { trace: 'retain-on-failure', actionTimeout: 8000 },
});
