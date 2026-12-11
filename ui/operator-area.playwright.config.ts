import { defineConfig } from '@playwright/test';

export default defineConfig({
  testDir: './e2e', testMatch: ['admin.spec.ts', 'admin-caps.spec.ts', 'admin-panel.spec.ts', 'admin-brain-skills.spec.ts', 'admin-narrow.spec.ts', 'admin-overview.spec.ts', 'admin-keys.spec.ts', 'admin-routing.spec.ts'], workers: 1,
  reporter: [['list']], outputDir: '../build/item0529-evidence/browser',
  use: { baseURL: 'http://127.0.0.1:5193', trace: 'retain-on-failure', actionTimeout: 5000 },
  webServer: {
    command: 'node node_modules/vite/bin/vite.js --host 127.0.0.1 --port 5193 --strictPort --config e2e/operator-area.vite.config.ts',
    url: 'http://127.0.0.1:5193', reuseExistingServer: false,
  },
});
