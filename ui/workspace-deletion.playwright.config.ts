import { defineConfig } from '@playwright/test';
//  S10: the workspace deletion confirmation on a fixture page; the host's answers are mocked. Own port, env-overridable.
const port = Number(process.env.WORKSPACE_DELETION_UI_PORT ?? 5572);
export default defineConfig({
  testDir: './e2e', testMatch: 'workspace-deletion.spec.ts', workers: 1,
  reporter: [['list']], outputDir: '../build/d272-evidence/workspace-deletion',
  use: { baseURL: `http://127.0.0.1:${port}`, trace: 'retain-on-failure', actionTimeout: 5000 },
  webServer: {
    command: `node node_modules/vite/bin/vite.js --host 127.0.0.1 --port ${port} --strictPort --config e2e/workspace-deletion.vite.config.ts`,
    url: `http://127.0.0.1:${port}/e2e/workspace-deletion.html`, reuseExistingServer: false,
  },
});
