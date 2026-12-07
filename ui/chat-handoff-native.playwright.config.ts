import { defineConfig } from '@playwright/test';
// a hand-off on the real host, followed by an open chat page with no reload (tests_e2e/test_chat_handoff_browser.py starts the
// host, its worker and a scripted model; this config serves the page with Vite and proxies the public channel to that host).
const port = Number(process.env.CHAT_E2E_PORT ?? 5463);
export default defineConfig({
  testDir: './e2e', testMatch: 'chat-handoff-native.spec.ts', workers: 1, timeout: 90_000,
  reporter: [['list']], outputDir: '../build/d706-evidence/chat-handoff',
  use: { baseURL: `http://127.0.0.1:${port}`, trace: 'retain-on-failure', actionTimeout: 8000 },
  webServer: {
    command: `node node_modules/vite/bin/vite.js --host 127.0.0.1 --port ${port} --strictPort --config e2e/chat-delivery.vite.config.ts`,
    url: `http://127.0.0.1:${port}/chat.html`, reuseExistingServer: false,
  },
});
