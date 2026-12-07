import { defineConfig } from "@playwright/test";

// No machine-specific path: AGENTOGAMI_E2E_PYTHON wins, then the repo venv for this platform.
const python = process.env.AGENTOGAMI_E2E_PYTHON
  ?? (process.platform === "win32" ? "..\\.venv\\Scripts\\python.exe" : "../.venv/bin/python");

// Own ports, so this run can sit beside others: AGENTOGAMI_E2E_API_PORT (the offline host) and AGENTOGAMI_E2E_UI_PORT.
const apiPort = process.env.AGENTOGAMI_E2E_API_PORT ?? "8130";
const uiPort = process.env.AGENTOGAMI_E2E_UI_PORT ?? "5173";
const baseURL = `http://localhost:${uiPort}`;
// tests_e2e/serve_offline.py:OWNER_TOKEN (a test pins that they are the same); the page keeps it where the sign-in does.
const ownerToken = "akt-e2e-owner-6f1c0e9d2b7a4c58a1e3f0b9d7c6e5a4";

// Ring 3 (E2E-TEST-SYSTEM §3, 05.22): real Chromium against the real UI dev server and the ONE host. The offline
// backend (tests_e2e/serve_offline.py) is the host with a scripted model, on a fresh schema of the test Postgres
// (AGENTOGAMI_TEST_DATABASE_URL, a database named *_test); the vite dev server proxies /api to it. Both are started
// and health-waited here. This config runs studio.spec.ts only; the other specs have their own configs.
// StrictMode (main.tsx) is on in dev, which is exactly where the mount/unmount
// crash the founder hit reproduces.
export default defineConfig({
  testDir: "./e2e",
  testMatch: "studio.spec.ts",
  timeout: 60_000,
  fullyParallel: false,
  workers: 1,
  reporter: [["list"]],
  outputDir: "../tests_e2e/artifacts/ring3",
  use: {
    baseURL,
    storageState: { cookies: [], origins: [{ origin: baseURL, localStorage: [{ name: "agentogami_token", value: ownerToken }] }] },
    screenshot: "only-on-failure",
    trace: "retain-on-failure",
  },
  // reuseExistingServer: FALSE, always. A reused stale server on the port (a live
  // host left from a manual run) silently made Ring 3 test the WRONG
  // backend — a live brain instead of the deterministic scripted one, so
  // a scripted assertion "hung" on live latency. Determinism demands a fresh,
  // known backend every run (E2E-TEST-SYSTEM §2.6 isolation). Ring-3 find on
  // itself, 2026-07-09.
  webServer: [
    {
      command: `"${python}" ../tests_e2e/serve_offline.py`,
      env: { PORT: apiPort, WORKSPACES_DIR: "../tests_e2e/artifacts/ring3-ws" },
      url: `http://127.0.0.1:${apiPort}/api/healthz`,
      reuseExistingServer: false,
      timeout: 60_000,
    },
    {
      command: `npm run dev -- --port ${uiPort} --strictPort`,
      env: { AGENTOGAMI_API_URL: `http://127.0.0.1:${apiPort}` },
      url: baseURL,
      reuseExistingServer: false,
      timeout: 30_000,
    },
  ],
});
