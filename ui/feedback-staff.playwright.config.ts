import { defineConfig } from '@playwright/test';
// 05.55: the staff Flag and the feedback switch on a fixture page; the host's answers are mocked. Own port, env-overridable.
const port = Number(process.env.FEEDBACK_UI_PORT ?? 5559);
export default defineConfig({
  testDir: './e2e', testMatch: 'feedback-staff.spec.ts', workers: 1,
  reporter: [['list']], outputDir: '../build/item0555-evidence/staff',
  use: { baseURL: `http://127.0.0.1:${port}`, trace: 'retain-on-failure', actionTimeout: 5000 },
  webServer: {
    command: `node node_modules/vite/bin/vite.js --host 127.0.0.1 --port ${port} --strictPort --config e2e/feedback-staff.vite.config.ts`,
    url: `http://127.0.0.1:${port}/e2e/feedback-staff.html`, reuseExistingServer: false,
  },
});
