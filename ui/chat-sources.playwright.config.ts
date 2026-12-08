import { defineConfig } from '@playwright/test';
// P39: the sources under a finished answer in the delivered chat page. The host is mocked at the network edge (the
// public channel's routes), so this runs with the other fixture specs; chat-delivery.spec.ts is the same page against the
// real host.
const port = Number(process.env.CHAT_SOURCES_PORT ?? 5469);
export default defineConfig({
  testDir: './e2e', testMatch: 'chat-sources.spec.ts', workers: 1, timeout: 60_000,
  reporter: [['list']], outputDir: '../build/p39-evidence/chat-sources',
  use: { baseURL: `http://127.0.0.1:${port}`, trace: 'retain-on-failure', actionTimeout: 8000 },
  webServer: {
    command: `node node_modules/vite/bin/vite.js --host 127.0.0.1 --port ${port} --strictPort --config e2e/chat-sources.vite.config.ts`,
    url: `http://127.0.0.1:${port}/chat.html`, reuseExistingServer: false,
  },
});
