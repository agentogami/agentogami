import { defineConfig } from '@playwright/test';

//  / spec B7: Studio's billing journeys against the REAL host, unmocked. The backend is tests_e2e/serve_offline.py in billing mode
// (AGENTOGAMI_E2E_BILLING=1): the one host with a scripted model on a fresh schema of the test Postgres, the production billing.yaml, and
// billingkit's in-memory Stripe as its gateway (test-only; see that file's docstring). Run (the interpreter must see billingkit and the
// test database, as `~/agentogami-env/billing-pytest.sh` sets up for pytest):
//   AGENTOGAMI_TEST_DATABASE_URL=... AGENTOGAMI_E2E_PYTHON=... npx playwright test --config billing-real.playwright.config.ts
// BILLING_E2E_PREVIEW=1 serves a production build from an isolated folder instead of the dev server (a machine with no free file
// watchers cannot start vite's dev server, ENOSPC/EMFILE). Own ports, so it can sit beside other runs: AGENTOGAMI_E2E_API_PORT,
// AGENTOGAMI_E2E_HOOK_PORT, AGENTOGAMI_E2E_UI_PORT.
const python = process.env.AGENTOGAMI_E2E_PYTHON
  ?? (process.platform === 'win32' ? '..\\.venv\\Scripts\\python.exe' : '../.venv/bin/python');
const apiPort = process.env.AGENTOGAMI_E2E_API_PORT ?? '8163';
const hookPort = process.env.AGENTOGAMI_E2E_HOOK_PORT ?? '8164';
const uiPort = process.env.AGENTOGAMI_E2E_UI_PORT ?? '5263';
process.env.AGENTOGAMI_E2E_HOOK_PORT = hookPort;   // the journeys (workers) read it
const baseURL = `http://127.0.0.1:${uiPort}`;
const preview = process.env.BILLING_E2E_PREVIEW === '1';
const out = '../build/billing-real-dist';

export default defineConfig({
  testDir: './e2e', testMatch: ['billing-real.spec.ts'], workers: 1, timeout: 60_000, fullyParallel: false,
  reporter: [['list']], outputDir: '../build/billing-real-evidence/browser',
  use: { baseURL, trace: 'retain-on-failure', actionTimeout: 5000 },
  // reuseExistingServer is false, always: a stale backend would test the wrong billing (the Ring-3 rule, playwright.config.ts).
  webServer: [
    {
      command: `"${python}" ../tests_e2e/serve_offline.py`,
      env: { PORT: apiPort, WORKSPACES_DIR: '../tests_e2e/artifacts/billing-real-ws', AGENTOGAMI_E2E_BILLING: '1',
        AGENTOGAMI_E2E_PUBLIC_URL: baseURL, AGENTOGAMI_E2E_HOOK_PORT: hookPort },
      url: `http://127.0.0.1:${apiPort}/api/healthz`, reuseExistingServer: false, timeout: 90_000,
    },
    {
      command: preview
        ? `node node_modules/vite/bin/vite.js build --outDir ${out} --emptyOutDir && node node_modules/vite/bin/vite.js preview --host 127.0.0.1 --port ${uiPort} --strictPort --outDir ${out}`
        : `node node_modules/vite/bin/vite.js --host 127.0.0.1 --port ${uiPort} --strictPort`,
      env: { AGENTOGAMI_API_URL: `http://127.0.0.1:${apiPort}` },
      url: baseURL, reuseExistingServer: false, timeout: 240_000,
    },
  ],
});
