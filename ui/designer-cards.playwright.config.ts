import { defineConfig } from '@playwright/test';
export default defineConfig({
  testDir: './e2e', testMatch: ['designer-cards.spec.ts', 'knowledge-sources.spec.ts', 'knowledge-summary.spec.ts', 'improvement-cards.spec.ts', 'live-step.spec.ts', 'live-panel.spec.ts', 'live-starters.spec.ts', 'download-panel.spec.ts', 'pasted-key.spec.ts'], workers: 1, timeout: 30000,
  reporter: [['list']], outputDir: '../build/designer-cards-browser',
  use: { baseURL: 'http://127.0.0.1:5871', trace: 'retain-on-failure', actionTimeout: 5000 },
  webServer: {
    command: `"${process.execPath}" node_modules/vite/bin/vite.js --host 127.0.0.1 --port 5871 --strictPort --config e2e/designer-cards.vite.config.ts`,
    url: 'http://127.0.0.1:5871', reuseExistingServer: false,
  },
});
