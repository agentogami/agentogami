import { defineConfig } from '@playwright/test';
// the team invites journeys on the real host (tests_e2e/test_team_invites_browser.py starts it and names the spec in TEAM_SPEC).
export default defineConfig({
  testDir: './e2e', testMatch: process.env.TEAM_SPEC || 'team-invites.spec.ts', workers: 1, timeout: 150_000,
  reporter: [['list']], outputDir: '../build/team-invites-browser',
  use: { baseURL: 'http://127.0.0.1:5193', trace: 'retain-on-failure', actionTimeout: 10_000 },
  webServer: {
    command: 'node node_modules/vite/bin/vite.js build --config e2e/team-invites.vite.config.ts && node node_modules/vite/bin/vite.js preview --host 127.0.0.1 --port 5193 --strictPort --config e2e/team-invites.vite.config.ts',
    url: 'http://127.0.0.1:5193', reuseExistingServer: false, timeout: 150_000,
  },
});
