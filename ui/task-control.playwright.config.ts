import { defineConfig } from '@playwright/test';

// Studio's background-task control, with the host mocked at the network edge. The real host, ownership and cancellation
// guarantees are tests/hosts/test_task_control_routes.py.
export default defineConfig({
  testDir: './e2e', testMatch: 'task-control.spec.ts', workers: 1, timeout: 30000,
  reporter: [['list']], outputDir: '../build/task-control-evidence/browser',
  use: { baseURL: 'http://127.0.0.1:5454', trace: 'retain-on-failure' },
  webServer: {
    command: 'node node_modules/vite/bin/vite.js --host 127.0.0.1 --port 5454 --strictPort --config e2e/task-control.vite.config.ts',
    url: 'http://127.0.0.1:5454', reuseExistingServer: false,
  },
});
