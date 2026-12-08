import { defineConfig } from '@playwright/test';
// Studio redesign, track 1 (plan 2026-11-29, slices 1 to 4): the journey meter, the three looks and the conversation-first cards.
// UI-only fixtures: the host is answered at the network edge. Its own port (REDESIGN_PORT); REDESIGN_MATCH narrows the specs.
const port = Number(process.env.REDESIGN_PORT ?? 5741);
export default defineConfig({
  testDir: './e2e', testMatch: process.env.REDESIGN_MATCH ?? ['journey-nonexpert.spec.ts', 'redesign-*.spec.ts'], workers: 1,
  reporter: [['list']], outputDir: `../build/redesign-evidence/${port}`,
  use: { baseURL: `http://127.0.0.1:${port}`, trace: 'retain-on-failure', actionTimeout: 5000 },
  webServer: {
    command: `node node_modules/vite/bin/vite.js --host 127.0.0.1 --port ${port} --strictPort --config e2e/redesign.vite.config.ts`,
    url: `http://127.0.0.1:${port}`, reuseExistingServer: false,
  },
});
