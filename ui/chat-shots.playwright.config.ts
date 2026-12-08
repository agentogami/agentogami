import { defineConfig } from '@playwright/test';
// the screenshot tour of the chat page and widget (e2e/chat-shots.spec.ts). Evidence only. Not in the fixture run. The folder is
// CHAT_SHOTS_DIR (outside the repo).
const port = Number(process.env.CHAT_SHOTS_PORT ?? 5475);
export default defineConfig({
  testDir: './e2e', testMatch: 'chat-shots.spec.ts', workers: 1, timeout: 120_000,
  reporter: [['list']], outputDir: '../build/d522-evidence/chat-shots',
  use: { baseURL: `http://127.0.0.1:${port}`, actionTimeout: 8000 },
  webServer: {
    command: `node node_modules/vite/bin/vite.js --host 127.0.0.1 --port ${port} --strictPort --config e2e/chat-progress.vite.config.ts`,
    url: `http://127.0.0.1:${port}/chat.html`, reuseExistingServer: false, env: { CHAT_PROGRESS_PORT: String(port) },
  },
});
