import { defineConfig } from '@playwright/test';
import os from 'node:os';
import path from 'node:path';

// Lane B: real Chromium against the running e2e-b Compose stack (see stack/stack.sh). One worker: the specs share one stack,
// one offline gateway and its request log. Reporters: console + a JSON file beside the ledger.
const HOME = process.env.E2E_B_HOME ?? path.join(os.homedir(), 'agentogami-temp/claude-gates/stage5/e2e-b');
export default defineConfig({
  testDir: './specs',
  testMatch: /.*\.spec\.ts/,
  timeout: 300_000,
  expect: { timeout: 15_000 },
  fullyParallel: false,
  workers: 1,
  retries: 0,
  reporter: [['list'], ['json', { outputFile: path.join(HOME, 'logs/playwright-last.json') }]],
  outputDir: path.join(HOME, 'logs/pw-output'),
  use: { trace: 'retain-on-failure', actionTimeout: 20_000, navigationTimeout: 30_000 },
});
