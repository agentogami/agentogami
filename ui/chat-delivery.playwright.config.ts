import { defineConfig } from '@playwright/test';
// 05.53 / 05.57: the delivered chat page and widget against the real host. Its own port (env-overridable), so it can
// run beside the other native specs on a shared machine.
const port = Number(process.env.CHAT_E2E_PORT ?? 5453);
export default defineConfig({
  testDir: './e2e', testMatch: 'chat-delivery.spec.ts', workers: 1, timeout: 60_000,
  reporter: [['list']], outputDir: '../build/item0553-evidence/chat',
  // The test host is on loopback and the embedding "site" is a routed public name, which Chromium's local-network
  // checks refuse; a real deployment's host is a public name. Only those checks are turned off, never CORS.
  use: { baseURL: `http://127.0.0.1:${port}`, trace: 'retain-on-failure', actionTimeout: 8000,
    launchOptions: { args: ['--disable-features=LocalNetworkAccessChecks,PrivateNetworkAccessSendPreflights,BlockInsecurePrivateNetworkRequests'] } },
  webServer: {
    command: `node node_modules/vite/bin/vite.js --host 127.0.0.1 --port ${port} --strictPort --config e2e/chat-delivery.vite.config.ts`,
    url: `http://127.0.0.1:${port}/chat.html`, reuseExistingServer: false,
  },
});
