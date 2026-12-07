import { defineConfig } from '@playwright/test';
//  / #85 items 4, 6, 7, 11: the delivered chat page and widget with live progress steps, Stop, New conversation, starters, copy, readable
// source titles and the widget's not-allowed warning. The host is mocked at the network edge, so it needs nothing else.
const port = Number(process.env.CHAT_PROGRESS_PORT ?? 5473);
export default defineConfig({
  testDir: './e2e', testMatch: 'chat-progress.spec.ts', workers: 1, timeout: 60_000,
  reporter: [['list']], outputDir: '../build/d522-evidence/chat-progress',
  use: { baseURL: `http://127.0.0.1:${port}`, trace: 'retain-on-failure', actionTimeout: 8000 },
  webServer: {
    command: `node node_modules/vite/bin/vite.js --host 127.0.0.1 --port ${port} --strictPort --config e2e/chat-progress.vite.config.ts`,
    url: `http://127.0.0.1:${port}/chat.html`, reuseExistingServer: false,
  },
});
