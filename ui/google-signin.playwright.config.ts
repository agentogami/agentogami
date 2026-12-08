import { defineConfig } from '@playwright/test';
// Studio's side of "Continue with Google". UI-only fixtures: /api/auth/* and the pages' reads are mocked at the network edge.
const port = Number(process.env.GOOGLE_SIGNIN_PORT ?? 5894);
export default defineConfig({
  testDir: './e2e', testMatch: ['google-signin.spec.ts', 'signed-out-welcome.spec.ts'], workers: 1,
  reporter: [['list']], outputDir: `../build/google-signin-evidence/${port}`,
  use: { baseURL: `http://127.0.0.1:${port}`, trace: 'retain-on-failure', actionTimeout: 5000 },
  webServer: {
    command: `node node_modules/vite/bin/vite.js --host 127.0.0.1 --port ${port} --strictPort --config e2e/google-signin.vite.config.ts`,
    url: `http://127.0.0.1:${port}`, reuseExistingServer: false,
  },
});
